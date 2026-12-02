"""Stateful recommender engine: owns the mutable fact/rule base, runs the
multi-stage ASP solve, and answers "why" questions for the GUI.

This replaces the module-level globals and string-index parsing of the
original prototype with an explicit class and clingo's Symbol API.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import NamedTuple

import clingo

import domain
from verbalize import GUARDS, describe_atom, describe_rule, verbalize_atom, verbalize_preference
from solver import (
    AnswerSet,
    parse_preferences,
    preference_rank,
    rank_by_preference,
    render_rules,
    render_statements,
    solve,
)


class Recommendation(NamedTuple):
    day: str
    goal: str
    action: str


class Explanation(NamedTuple):
    fact: clingo.Symbol
    rule: tuple[str, str]  # (head, body) as written in domain.py
    prerequisites: list[clingo.Symbol]


class ProposedFact(NamedTuple):
    """The fact the user just tried to add. Offered as a resolution option
    meaning "don't add it" - it was never actually inserted into the fact
    base, so resolving via this option requires no removal at all."""

    category: str
    fact: str


class RemovableFact(NamedTuple):
    """An existing fact that, if removed, would resolve a conflict."""

    category: str
    fact: str


class RemovableRule(NamedTuple):
    """A hard-knowledge rule that, if removed, would resolve a conflict."""

    rule: tuple[str, str]


class ProposedRule(NamedTuple):
    """The hard rule the user just tried to add (the typed text, so it can
    be retried). Like `ProposedFact`, offered as a "don't add it" resolution
    option - it was never actually stored, so nothing needs removing."""

    prerequisites: str
    consequence: str

    @property
    def rule(self) -> tuple[str, str]:
        return self.consequence, self.prerequisites


ConflictOption = ProposedFact | ProposedRule | RemovableFact | RemovableRule


class PreferenceExplanation(NamedTuple):
    """Why `fact` - true in one of this stage's own answer sets - wasn't
    the one picked. `tie` means neither side actually won on preference:
    the current pick only came out first because of arbitrary solver
    ordering, not because it matched an earlier preference."""

    category: str
    fact: str
    current_preference: str | None  # preference the chosen answer set matched, if any
    desired_preference: str | None  # preference the best alternative matched, if any
    tie: bool


class EngineState(NamedTuple):
    """A snapshot of everything `RecommenderEngine` mutates, so the GUI's
    back button can restore it and undo whatever changes were made on the
    screen it's leaving."""

    context_facts: list[str]
    goal_facts: list[str]
    action_facts: list[str]
    context_knowledge: list[tuple[str, str]]
    goal_knowledge: list[tuple[str, str]]
    action_knowledge: list[tuple[str, str]]
    context_defaults: list[tuple[str, str]]
    goal_defaults: list[tuple[str, str]]
    action_defaults: list[tuple[str, str]]
    context_preferences: list[str]
    goal_preferences: list[str]
    action_preferences: list[str]
    knowledge_solution: AnswerSet | None
    context_solution: AnswerSet | None
    goal_solution: AnswerSet | None
    action_solution: AnswerSet | None
    context_answer_sets: list[AnswerSet]
    goal_answer_sets: list[AnswerSet]
    action_answer_sets: list[AnswerSet]


class ConflictReport(NamedTuple):
    """Why `add_fact` failed, and every fact/rule whose removal would
    resolve it (always including the proposed fact itself, as a "don't add
    it" option). Any line in `message` indented by 8 spaces is a
    `describe_rule_variables` legend, not prose (a rule quote is only
    indented 4) - the GUI renders those lines in its muted style instead of
    the normal one (see `App.show_conflict_report`)."""

    message: str
    options: list[ConflictOption]


class Inconsistent(Exception):
    """Raised when a proposed fact would make the knowledge base
    unsatisfiable. `report` is set for conflicts raised by `add_fact` (see
    `ConflictReport`) and `None` for other, unrelated solve failures (e.g.
    `run_pipeline`)."""

    def __init__(self, message: str, report: ConflictReport | None = None) -> None:
        super().__init__(message)
        self.report = report


class InvalidRule(Exception):
    """Raised by `add_rule` when the entered text isn't a usable clingo rule
    (empty prerequisites, a syntax error, an unsafe variable, ...)."""


def _negate(fact: str) -> str:
    return fact[1:] if fact.startswith("-") else f"-{fact}"


def _describe_facts(facts) -> str:
    """Facts as a quoted, comma-separated English list, for messages."""
    return ", ".join(f"\"{describe_atom(fact)}\"" for fact in facts)


def replacement_fact(old_fact: str, new_value: str) -> str:
    """Rebuild `old_fact` (e.g. `dailygoal(7,creativity)`) with its trailing
    argument swapped for `new_value` - every tracked fact is
    `predicate(day, value)`, so only the value ever needs to change."""
    symbol = clingo.parse_term(old_fact)
    return f"{symbol.name}({symbol.arguments[0]},{new_value.strip()})"


_NEG_PREFIX = "neg__"

# A classical-negation `-` directly before an atom - not a minus sign in
# arithmetic like `D-1`, which follows a word character and precedes a
# digit or variable rather than a lowercase predicate name.
_NEGATED_ATOM = re.compile(r"(?<![\w)])-(?=[a-z])")


def _rename_negated(text: str) -> str:
    """Rewrite every classically negated atom `-p(...)` in `text` as
    `neg__p(...)` - see `RecommenderEngine._rewrite_diagnostic`."""
    return _NEGATED_ATOM.sub(_NEG_PREFIX, text)


def split_body(body: str) -> list[str]:
    """Split an ASP rule body into its top-level comma-separated literals,
    ignoring commas nested inside a literal's argument list."""
    terms = []
    depth = 0
    current = []
    for char in body:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char == "," and depth == 0:
            terms.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    if current:
        terms.append("".join(current).strip())
    return terms


_VARIABLE_LABELS = {"D": "day", "G": "goal", "A": "action"}

# Which fact list to search when resolving one of _VARIABLE_LABELS from a
# rule body term - see `RecommenderEngine._resolve_variable_from_facts`.
_PREDICATE_FACTS = {
    "dailyenergylevel": "context_facts",
    "dailyweather": "context_facts",
    "dailyfriendavailable": "context_facts",
    "dailygoal": "goal_facts",
    "dailyaction": "action_facts",
}


# Which knowledge category a rule belongs in, by its consequence's predicate
# - see `_rule_category`.
_PREDICATE_CATEGORIES = {
    "dailyenergylevel": "context",
    "dailyweather": "context",
    "dailyfriendavailable": "context",
    "dailygoal": "goal",
    "achieves": "goal",
    "achieved": "goal",
    "dailyaction": "action",
}

_STAGE_ORDER = ["context", "goal", "action"]


def _rule_category(head: str, body: str) -> str:
    """The knowledge list (`context`, `goal` or `action`) a user-entered
    rule is filed under: its consequence's category if that's a known
    predicate, otherwise the latest stage any prerequisite refers to, and
    `action` if nothing matches. Every hard rule is in scope for every
    solving stage anyway, so this only decides where the rule is kept."""
    if head:
        category = _PREDICATE_CATEGORIES.get(_predicate_args(head)[0])
        if category is not None:
            return category
    body_categories = {
        _PREDICATE_CATEGORIES.get(_predicate_args(term.removeprefix("not "))[0])
        for term in split_body(body)
    }
    for category in reversed(_STAGE_ORDER):
        if category in body_categories:
            return category
    return "action"


def _normalise_rule(prerequisites: str, consequence: str) -> tuple[str, str]:
    """The (head, body) of a rule typed into the GUI, without surrounding
    whitespace or a trailing `.`."""
    body = prerequisites.strip().rstrip(".").strip()
    head = consequence.strip().rstrip(".").strip()
    if not body:
        raise InvalidRule("Please enter at least one prerequisite.")
    return head, body


def _is_default_rule(head: str, body: str) -> bool:
    """Whether `head :- body` is a default rule: one that only applies when
    the opposite of its consequence isn't known, i.e. `not -<head>` (or
    `not <atom>` for a negated head `-<atom>`) is among its prerequisites."""
    expected = re.sub(r"\s", "", _negate(head))
    return any(
        term.startswith("not ") and re.sub(r"\s", "", term[4:]) == expected
        for term in split_body(body)
    )


def _solve_checked(background: str, program: str) -> list[AnswerSet]:
    """`solve`, but a clingo error (syntax error, unsafe variable, ...) in
    a rule the user typed is raised as `InvalidRule` carrying clingo's own
    explanation."""
    messages: list[str] = []
    try:
        return solve(background, program, logger=lambda _code, message: messages.append(message))
    except RuntimeError as error:
        # clingo prefixes each message with a `<block>:line:col:` location
        # into the combined program text, which is meaningless to the user
        # - keep only what follows.
        details = " ".join(
            re.sub(r"(?m)^\s*<block>:[\d:-]+:\s*", "", message)
            .replace("[#inc_base];", "")
            .replace("\n", " ")
            .strip()
            for message in messages
            if "error" in message
        ) or str(error)
        raise InvalidRule(f"That isn't a valid clingo rule: {details}") from error


def _parse_sort(definition: str) -> tuple[str, list[str]]:
    """A sort definition like `"weather(good;bad)"` -> `("weather", ["good", "bad"])`."""
    name, _, rest = definition.partition("(")
    return name, rest.rstrip(")").split(";")


_SORT_VALUES = dict(
    _parse_sort(definition)
    for definition in domain.CONTEXT_DEFINITIONS + domain.GOAL_DEFINITIONS + domain.ACTION_DEFINITIONS
)

# Valid values for each mutable fact predicate's trailing argument, used by
# the GUI to populate the read-only dropdown offered when entering a new
# fact value (see gui.py's RowLayout.combobox and its two call sites).
# dailyfriendavailable has no ASP sort of its own (true/false only ever
# appear as literal argument values in facts/rules), so it's hardcoded.
FACT_VALUE_OPTIONS: dict[str, list[str]] = {
    "dailyenergylevel": _SORT_VALUES["energylevel"],
    "dailyweather": _SORT_VALUES["weather"],
    "dailyfriendavailable": ["true", "false"],
    "dailygoal": _SORT_VALUES["goal"],
    "dailyaction": _SORT_VALUES["activity"],
}


def _predicate_args(term: str) -> tuple[str, list[str]]:
    """The predicate name and comma-separated argument texts of a
    predicate-shaped ASP term like `dailygoal(D,G)` (a leading `-` for
    classical negation, if present, is ignored)."""
    text = term.strip().lstrip("-")
    name, _, rest = text.partition("(")
    return name.strip(), (split_body(rest.rstrip(")")) if rest else [])


def _by_day(pair: tuple[clingo.Symbol, clingo.Symbol]) -> tuple[int, str]:
    """Sort key for a clashing (positive, negative) pair: by the day it is
    about (atoms without one first), then by its text."""
    arguments = pair[0].arguments
    has_day = bool(arguments) and arguments[0].type == clingo.SymbolType.Number
    return (arguments[0].number if has_day else 0), str(pair[0])


_VARIABLE = re.compile(r"^[A-Z]\w*$")
_VARIABLE_ANYWHERE = re.compile(r"\b[A-Z]\w*\b")


def _match_head(head: str, symbol: clingo.Symbol) -> dict[str, clingo.Symbol] | None:
    """The variable values that make the rule head `head` equal `symbol`, or
    None if it can't (another predicate or sign, a different constant, or an
    argument that is an expression like `D+1`)."""
    if head.strip().startswith("-") == symbol.positive:
        return None
    name, args = _predicate_args(head)
    if name != symbol.name or len(args) != len(symbol.arguments):
        return None
    bindings: dict[str, clingo.Symbol] = {}
    for arg, value in zip(args, symbol.arguments):
        if _VARIABLE.match(arg):
            if bindings.setdefault(arg, value) != value:
                return None
        elif arg != str(value):
            return None
    return bindings


def _substitute_variable(text: str, variable: str, value: str) -> str:
    return re.sub(rf"\b{variable}\b", value, text)


@dataclass
class RecommenderEngine:
    context_facts: list[str] = field(default_factory=lambda: list(domain.DEFAULT_CONTEXT_FACTS))
    goal_facts: list[str] = field(default_factory=lambda: list(domain.DEFAULT_GOAL_FACTS))
    action_facts: list[str] = field(default_factory=lambda: list(domain.DEFAULT_ACTION_FACTS))
    # The non-default ("hard") rules, mutable so any of them can be removed
    # as a conflict-resolution option, and new ones added from the GUI's
    # "Edit Rules" screen - see `add_rule`.
    context_knowledge: list[tuple[str, str]] = field(
        default_factory=lambda: list(domain.CONTEXT_KNOWLEDGE)
    )
    goal_knowledge: list[tuple[str, str]] = field(
        default_factory=lambda: list(domain.GOAL_KNOWLEDGE)
    )
    action_knowledge: list[tuple[str, str]] = field(
        default_factory=lambda: list(domain.ACTION_KNOWLEDGE)
    )
    # The default (soft) rules and integrity constraints applied in each
    # solving stage, mutable so new ones can be added from the GUI too -
    # see `add_default`.
    context_defaults: list[tuple[str, str]] = field(
        default_factory=lambda: list(domain.CONTEXT_DEFAULTS)
    )
    goal_defaults: list[tuple[str, str]] = field(
        default_factory=lambda: list(domain.GOAL_DEFAULTS)
    )
    action_defaults: list[tuple[str, str]] = field(
        default_factory=lambda: list(domain.ACTION_DEFAULTS)
    )
    context_preferences: list[str] = field(
        default_factory=lambda: list(domain.CONTEXT_PREFERENCES)
    )
    goal_preferences: list[str] = field(default_factory=lambda: list(domain.GOAL_PREFERENCES))
    action_preferences: list[str] = field(
        default_factory=lambda: list(domain.ACTION_PREFERENCES)
    )

    knowledge_solution: AnswerSet | None = field(default=None, init=False)
    context_solution: AnswerSet | None = field(default=None, init=False)
    goal_solution: AnswerSet | None = field(default=None, init=False)
    action_solution: AnswerSet | None = field(default=None, init=False)
    context_answer_sets: list[AnswerSet] = field(default_factory=list, init=False)
    goal_answer_sets: list[AnswerSet] = field(default_factory=list, init=False)
    action_answer_sets: list[AnswerSet] = field(default_factory=list, init=False)

    @property
    def hard_rules(self) -> list[tuple[str, str]]:
        """All hard rules, regardless of category."""
        return self.context_knowledge + self.goal_knowledge + self.action_knowledge

    # -- Snapshot/restore, for the GUI's back button to undo mutations -----

    def snapshot(self) -> EngineState:
        return EngineState(
            context_facts=list(self.context_facts),
            goal_facts=list(self.goal_facts),
            action_facts=list(self.action_facts),
            context_knowledge=list(self.context_knowledge),
            goal_knowledge=list(self.goal_knowledge),
            action_knowledge=list(self.action_knowledge),
            context_defaults=list(self.context_defaults),
            goal_defaults=list(self.goal_defaults),
            action_defaults=list(self.action_defaults),
            context_preferences=list(self.context_preferences),
            goal_preferences=list(self.goal_preferences),
            action_preferences=list(self.action_preferences),
            knowledge_solution=self.knowledge_solution,
            context_solution=self.context_solution,
            goal_solution=self.goal_solution,
            action_solution=self.action_solution,
            context_answer_sets=list(self.context_answer_sets),
            goal_answer_sets=list(self.goal_answer_sets),
            action_answer_sets=list(self.action_answer_sets),
        )

    def restore(self, state: EngineState) -> None:
        self.context_facts = list(state.context_facts)
        self.goal_facts = list(state.goal_facts)
        self.action_facts = list(state.action_facts)
        self.context_knowledge = list(state.context_knowledge)
        self.goal_knowledge = list(state.goal_knowledge)
        self.action_knowledge = list(state.action_knowledge)
        self.context_defaults = list(state.context_defaults)
        self.goal_defaults = list(state.goal_defaults)
        self.action_defaults = list(state.action_defaults)
        self.context_preferences = list(state.context_preferences)
        self.goal_preferences = list(state.goal_preferences)
        self.action_preferences = list(state.action_preferences)
        self.knowledge_solution = state.knowledge_solution
        self.context_solution = state.context_solution
        self.goal_solution = state.goal_solution
        self.action_solution = state.action_solution
        self.context_answer_sets = list(state.context_answer_sets)
        self.goal_answer_sets = list(state.goal_answer_sets)
        self.action_answer_sets = list(state.action_answer_sets)

    # -- Stage 1: compile the static knowledge base (vocabulary + facts) ----

    def _knowledge_base_program(
        self,
        context_facts: list[str] | None = None,
        goal_facts: list[str] | None = None,
        action_facts: list[str] | None = None,
    ) -> str:
        return (
            render_statements(domain.CONTEXT_DEFINITIONS)
            + render_statements(context_facts if context_facts is not None else self.context_facts)
            + render_statements(domain.GOAL_DEFINITIONS)
            + render_statements(goal_facts if goal_facts is not None else self.goal_facts)
            + render_statements(domain.ACTION_DEFINITIONS)
            + render_statements(action_facts if action_facts is not None else self.action_facts)
            + "#defined dailyaction/2. #defined dailyfriendavailable/2. "
        )

    def _hard_rules_text(self) -> str:
        """The non-default rules, rendered as ASP text. These stay in scope
        for every solving stage, since later stages depend on predicates
        (like `achieves/2`) that only the hard rules define."""
        return render_rules(self.hard_rules)

    def _solve_knowledge_base(self) -> list[AnswerSet]:
        return solve(self._hard_rules_text(), self._knowledge_base_program())

    # -- Full pipeline: context defaults -> goal defaults -> action defaults

    def run_pipeline(self) -> list[AnswerSet]:
        """Solve context, then goals, then actions, feeding each stage's
        top-ranked answer set into the next. Returns the ranked action-stage
        answer sets (the first is the chosen recommendation)."""
        knowledge_sets = self._solve_knowledge_base()
        if not knowledge_sets:
            raise Inconsistent("The fact base is contradictory.")
        self.knowledge_solution = knowledge_sets[0]

        context_sets = solve(
            self._hard_rules_text() + self.knowledge_solution.as_program(),
            render_rules(self.context_defaults) + "#defined dailyaction/2. ",
        )
        if not context_sets:
            raise Inconsistent("No consistent context defaults.")
        self.context_answer_sets = context_sets
        self.context_solution = rank_by_preference(context_sets, self.context_preferences)[0]

        goal_sets = solve(
            self._hard_rules_text() + self.context_solution.as_program(),
            render_rules(self.goal_defaults) + "#defined dailyaction/2. ",
        )
        if not goal_sets:
            raise Inconsistent("No consistent goal defaults.")
        self.goal_answer_sets = goal_sets
        self.goal_solution = rank_by_preference(goal_sets, self.goal_preferences)[0]

        action_sets = solve(
            self._hard_rules_text() + self.goal_solution.as_program(),
            render_rules(self.action_defaults) + render_rules(domain.OUTPUT_FORMATTING_RULES),
        )
        if not action_sets:
            raise Inconsistent("No consistent action defaults.")
        self.action_answer_sets = action_sets
        ranked_action_sets = rank_by_preference(action_sets, self.action_preferences)
        self.action_solution = ranked_action_sets[0]
        return ranked_action_sets

    def recommend(self) -> list[Recommendation]:
        """Run the pipeline and return the top-ranked week's recommendations."""
        return self.recommendations_from(self.run_pipeline()[0])

    @staticmethod
    def recommendations_from(answer_set: AnswerSet) -> list[Recommendation]:
        recommendations = [
            Recommendation(day=str(args[0]), goal=str(args[1]), action=str(args[2]))
            for symbol in answer_set.matching("recommendation", 3)
            for args in [symbol.arguments]
        ]
        recommendations.sort(key=lambda rec: domain.DAY_NUMBERS[rec.day])
        return recommendations

    def relevant_context(self, day_number: int) -> list[clingo.Symbol]:
        """The positive context facts recorded for `day_number` in the last
        context solve (e.g. `dailyenergylevel(2,high)`) - the classically
        negated ones the context defaults also derive (e.g.
        `-dailyenergylevel(2,low)`, `-dailyenergylevel(2,medium)`) are what
        that value *isn't*, not relevant context to show."""
        if self.context_solution is None:
            return []
        return [
            symbol
            for factor in domain.CONTEXT_FACTORS
            for symbol in self.context_solution.matching(factor, 2)
            if symbol.positive and symbol.arguments[0] == clingo.Number(day_number)
        ]

    # -- Explanation: trace a fact back to the hard-rule of shape ----------
    # -- `dailygoal(D,G) :- ...` that produced it, and its prerequisites in
    # -- the knowledge-base stage. ------------------------------------------

    def explain_goal(self, day_number: int, goal: str) -> Explanation | None:
        """Find the hard-knowledge rule of shape `dailygoal(D,G) :- ...`
        that derives `dailygoal(day_number, goal)`, using only an action
        already established *before* the goal-defaults stage (stage 3) ran
        - i.e. present in `context_solution`, which reflects stage 1 (the
        knowledge base: explicit facts + hard rules) and stage 2 (context
        defaults) only. The action-defaults stage (4) runs *after* goals
        are decided and typically picks an action *because of* the goal
        already set in stage 3 - explaining the goal via that action would
        be circular, so such actions (present only in `action_solution`,
        not yet in `context_solution`) don't count as an explanation here.
        (Weekend days can have two actions, one per goal, so matching on
        day alone isn't enough - it must also be one that achieves this
        specific goal.)"""
        fact = clingo.parse_term(f"dailygoal({day_number},{goal})")

        if self.context_solution is None:
            return None

        candidate_actions = {
            symbol.arguments[1]
            for symbol in self.context_solution.matching("dailyaction", 2)
            if symbol.positive and symbol.arguments[0] == clingo.Number(day_number)
        }
        actions_for_goal = {
            symbol.arguments[1]
            for symbol in self.context_solution.matching("achieves", 2)
            if symbol.positive and str(symbol.arguments[0]) == goal
        }
        action = next(iter(candidate_actions & actions_for_goal), None)
        if action is None:
            return None

        for rule in self.hard_rules:
            head, body = rule
            if head.replace(" ", "") != "dailygoal(D,G)":
                continue

            substituted_body = (
                body.replace("D", str(day_number)).replace("G", goal).replace("A", str(action))
            )
            prerequisite_terms = split_body(substituted_body)

            prerequisites = []
            for term in prerequisite_terms:
                try:
                    prerequisites.append(clingo.parse_term(term))
                except RuntimeError:
                    continue

            return Explanation(fact=fact, rule=rule, prerequisites=prerequisites)

        return None

    def explain_atom(self, symbol: clingo.Symbol) -> Explanation | None:
        """Like `explain_goal`, for any atom: the hard rule that derives
        `symbol` from the current situation (the knowledge base plus the
        context defaults) and that rule's prerequisites - the body atoms,
        without sort checks and comparisons - e.g. `achieves(exercising,
        swimming)` from `achieves(exercising,A) :- exerciseactivity(A)`.
        None if no rule derives it (an entered fact, a default or a
        definition)."""
        base = self.context_solution or self.knowledge_solution
        if base is None:
            return None
        definitions = render_statements(
            domain.CONTEXT_DEFINITIONS + domain.GOAL_DEFINITIONS + domain.ACTION_DEFINITIONS
        )
        for rule in self.hard_rules:
            head, body = rule
            bindings = _match_head(head, symbol) if head.strip() else None
            if bindings is None:
                continue
            for variable, value in bindings.items():
                body = _substitute_variable(body, variable, str(value))

            # Whatever the head leaves open is found by asking clingo which
            # values make the body true in the current situation.
            free = list(dict.fromkeys(_VARIABLE_ANYWHERE.findall(body)))
            marker = f"__bind({','.join(free)})" if free else "__bind"
            try:
                answers = solve(
                    definitions,
                    base.as_program() + f"{marker} :- {body}. ",
                    logger=lambda _code, _message: None,
                )
            except RuntimeError:
                continue
            found = sorted(
                (s for a in answers for s in a.matching("__bind")), key=str
            )
            if not found:
                continue
            for variable, value in zip(free, found[0].arguments):
                body = _substitute_variable(body, variable, str(value))

            prerequisites = []
            for term in split_body(body):
                try:
                    prerequisite = clingo.parse_term(term)
                except RuntimeError:
                    continue  # a comparison, `not ...`, ...
                if (
                    prerequisite.type == clingo.SymbolType.Function
                    and prerequisite.name not in GUARDS
                ):
                    prerequisites.append(prerequisite)
            return Explanation(fact=symbol, rule=rule, prerequisites=prerequisites)
        return None

    @staticmethod
    def is_definition(symbol: clingo.Symbol) -> bool:
        """Whether `symbol` is one of the fixed vocabulary facts of
        domain.py, such as `exerciseactivity(swimming)`."""
        values = _SORT_VALUES.get(symbol.name)
        return (
            symbol.positive
            and values is not None
            and len(symbol.arguments) == 1
            and str(symbol.arguments[0]) in values
        )

    def describe_rule_variables(
        self, rule: tuple[str, str], grounded: clingo.Symbol
    ) -> str | None:
        """A human-readable legend grounding `rule`'s D/G/A variables -
        wherever their values can be pinned down - to the concrete values
        of `grounded`, the concrete atom this rule was found to derive
        (e.g. `RemovableRule.grounded`, or an `Explanation.fact`), e.g.
        "D (day) = 2 (Tuesday), G (goal) = exercising, A (action) =
        swimming". Head variables come straight from `grounded`; any of
        D/G/A still unknown are looked up by matching the rule's body (with
        the already-known variables substituted in) against the current
        fact base - this is what recovers `A` above even though the rule's
        head (`dailygoal(D,G) :- dailyaction(D,A), achieves(G,A)`) only
        binds D and G directly. Variables that resolve to neither a head
        binding nor a fact-base match (a literal like `chores`, or an
        expression like `D+1` in the day-adjacency rules, with nothing
        pinning it down) are left out; returns None if none could be
        resolved at all."""
        head, body = rule
        _, head_args = _predicate_args(head)
        bindings: dict[str, clingo.Symbol] = {}
        substituted_body = body
        for arg, value in zip(head_args, grounded.arguments):
            if arg in _VARIABLE_LABELS:
                bindings[arg] = value
                substituted_body = _substitute_variable(substituted_body, arg, str(value))

        for var in _VARIABLE_LABELS:
            if var in bindings:
                continue
            value = self._resolve_variable_from_facts(substituted_body, var)
            if value is not None:
                bindings[var] = value
                substituted_body = _substitute_variable(substituted_body, var, str(value))

        parts = []
        for var, label in _VARIABLE_LABELS.items():
            if var not in bindings:
                continue
            value = bindings[var]
            text = f"{var} ({label}) = {value}"
            if var == "D" and value.type == clingo.SymbolType.Number:
                day_name = domain.DAY_NAMES.get(value.number)
                if day_name:
                    text += f" ({day_name.capitalize()})"
            parts.append(text)
        return ", ".join(parts) + "." if parts else None

    def _resolve_variable_from_facts(self, body: str, variable: str) -> clingo.Symbol | None:
        """Find `variable`'s value by matching a term of `body` (which
        should already have every other known variable substituted in)
        against the current fact base for that term's predicate."""
        for term in split_body(body):
            predicate, args = _predicate_args(term)
            facts_attr = _PREDICATE_FACTS.get(predicate)
            if facts_attr is None or variable not in args:
                continue
            index = args.index(variable)
            for fact_text in getattr(self, facts_attr):
                symbol = clingo.parse_term(fact_text)
                if symbol.name != predicate or not symbol.positive:
                    continue
                if len(symbol.arguments) != len(args):
                    continue
                if all(
                    i == index or args[i] == str(symbol.arguments[i])
                    for i in range(len(args))
                ):
                    return symbol.arguments[index]
        return None

    def remove_rule(self, rule: tuple[str, str]) -> None:
        for category in _STAGE_ORDER:
            rules = getattr(self, f"{category}_knowledge")
            if rule in rules:
                rules.remove(rule)
                return
        raise ValueError(f"unknown rule: {rule!r}")

    def remove_default(self, rule: tuple[str, str]) -> None:
        for category in _STAGE_ORDER:
            rules = getattr(self, f"{category}_defaults")
            if rule in rules:
                rules.remove(rule)
                return
        raise ValueError(f"unknown default rule: {rule!r}")

    def add_rule(self, prerequisites: str, consequence: str) -> str:
        """Add the hard rule `consequence :- prerequisites.`, after checking
        it's valid clingo and doesn't make the knowledge base contradictory.
        An empty consequence makes it an integrity constraint. Returns the
        category (see `_rule_category`) it was filed under."""
        rule = head, body = _normalise_rule(prerequisites, consequence)
        results = _solve_checked(
            self._hard_rules_text() + render_rules([rule]), self._knowledge_base_program()
        )
        category = _rule_category(head, body)
        if not results:
            # Temporarily add the rule so the diagnostics (which read
            # `hard_rules`) can see it, then put everything back.
            before = self.snapshot()
            getattr(self, f"{category}_knowledge").append(rule)
            proposed = ProposedRule(prerequisites=body, consequence=head)
            current_facts = {
                "context": list(self.context_facts),
                "goal": list(self.goal_facts),
                "action": list(self.action_facts),
            }
            try:
                report = self._report_rule_vs_rule(proposed, rule, current_facts)
                if report is None:
                    report = self._report_deep_conflict(
                        proposed, current_facts, self._knowledge_base_program()
                    )
            finally:
                self.restore(before)
            raise Inconsistent(report.message, report)

        getattr(self, f"{category}_knowledge").append(rule)
        return category

    # -- Explaining a rejected hard rule by the existing rules it opposes ----

    def _report_rule_vs_rule(
        self,
        proposed: ProposedRule,
        rule: tuple[str, str],
        trial_facts: dict[str, list[str]],
    ) -> ConflictReport | None:
        """Explain a new hard rule (`rule`, already appended to the rule
        lists) by the existing rules whose consequence is the negation of
        its own and whose prerequisites hold together with its own in the
        current situation (`_prerequisites_hold_now`) - those derive `p` and
        `-p` for the same atom. Returns None if there is no such rule, so the
        caller falls back to `_report_deep_conflict`."""
        head, _ = rule
        if not head:
            return None
        name, args = _predicate_args(head)
        negative = head.startswith("-")

        opposing = []
        for other in self.hard_rules:
            if other is rule or not other[0]:
                continue
            other_name, other_args = _predicate_args(other[0])
            if (
                other_name == name
                and len(other_args) == len(args)
                and other[0].startswith("-") != negative
                and self._prerequisites_hold_now(rule, other)
            ):
                opposing.append(other)
        if not opposing:
            return None

        options: list[ConflictOption] = [proposed]
        lines = []
        for other in opposing:
            lines.append(
                f"The new rule \"{describe_rule(rule)}\" conflicts with the existing rule "
                f"\"{describe_rule(other)}\": they draw opposite conclusions, and their "
                "prerequisites both hold in the current situation."
            )
            options.append(RemovableRule(other))
        options.extend(self._find_conflicting_facts(None, trial_facts))
        return ConflictReport(message="\n".join(lines), options=list(dict.fromkeys(options)))

    def _prerequisites_hold_now(
        self, new_rule: tuple[str, str], old_rule: tuple[str, str]
    ) -> bool:
        """Whether the bodies of two rules with opposite consequences both
        hold, for the same ground consequence, in the current situation: the
        current facts and what the existing hard rules derive from them
        (without `new_rule`, which would clash by construction). Values only
        assumed by default rules don't count. The old rule's variables are
        renamed apart and its head arguments equated with the new rule's. A
        rule clingo can't make sense of counts as not holding, so it is
        never blamed."""
        new_head, new_body = new_rule
        old_head, old_body = old_rule
        _, new_args = _predicate_args(new_head)
        _, old_args = _predicate_args(old_head)

        def rename(text: str) -> str:
            return re.sub(r"\b([A-Z][A-Za-z0-9]*)\b", r"\1_2", text)

        equalities = [f"{a} == {rename(b)}" for a, b in zip(new_args, old_args)]
        overlap = ", ".join([new_body, rename(old_body), *equalities])

        others = [r for r in self.hard_rules if r is not new_rule]
        program = (
            render_statements(
                domain.CONTEXT_DEFINITIONS + domain.GOAL_DEFINITIONS + domain.ACTION_DEFINITIONS
            )
            + render_rules(others)
            + self._knowledge_base_program()
            + f"prerequisites_overlap :- {overlap}. :- not prerequisites_overlap. "
        )
        # One answer set is enough to show that both bodies hold.
        try:
            control = clingo.Control(["1"], logger=lambda _code, _message: None)
            control.add("base", [], program)
            control.ground([("base", [])])
            return bool(control.solve().satisfiable)
        except RuntimeError:
            return False

    def add_default(self, prerequisites: str, consequence: str) -> str:
        """Add the soft (default) rule `consequence :- prerequisites.` to the
        defaults of the stage its consequence belongs to (see
        `_rule_category`), after checking it really is a default rule (see
        `_is_default_rule`), that it's valid clingo, and that the pipeline
        still finds a consistent week with it. Returns the category."""
        rule = head, body = _normalise_rule(prerequisites, consequence)
        if not head:
            raise InvalidRule("A soft rule needs a consequence.")
        if not _is_default_rule(head, body):
            raise InvalidRule(
                "This is a hard rule, not a soft one: a soft (default) rule only "
                "applies when nothing says otherwise, so its prerequisites must "
                f"include `not {_negate(head)}`. Add that, or select \"Hard rule\" instead."
            )
        # Checked on its own first: the pipeline's solves would only print
        # clingo's error messages to stderr.
        _solve_checked(render_rules([rule]), "")

        category = _rule_category(head, body)
        before = self.snapshot()
        getattr(self, f"{category}_defaults").append(rule)
        try:
            self.run_pipeline()
        except Inconsistent as error:
            self.restore(before)
            raise Inconsistent(f"With this rule there's no consistent week: {error}") from error
        return category

    # -- Explaining a default value that lost to preference ranking --------

    def explain_preference(self, category: str, fact: str) -> PreferenceExplanation | None:
        """If `fact` is already true in one of this stage's own answer sets,
        explain why it wasn't the one chosen. Returns None if `fact` isn't
        achievable at this stage at all (the caller should fall back to
        `add_fact`)."""
        symbol = clingo.parse_term(fact)
        stage_answer_sets = getattr(self, f"{category}_answer_sets")
        matching = [answer_set for answer_set in stage_answer_sets if symbol in answer_set]
        if not matching:
            return None

        preferences = getattr(self, f"{category}_preferences")
        parsed = parse_preferences(preferences)
        desired = rank_by_preference(matching, preferences)[0]
        desired_rank = preference_rank(desired, parsed)
        current_solution = getattr(self, f"{category}_solution")
        current_rank = preference_rank(current_solution, parsed)

        return PreferenceExplanation(
            category=category,
            fact=fact,
            current_preference=(
                preferences[current_rank] if current_rank < len(preferences) else None
            ),
            desired_preference=(
                preferences[desired_rank] if desired_rank < len(preferences) else None
            ),
            tie=(current_rank == desired_rank),
        )

    def prefer(self, category: str, fact: str) -> None:
        """Give `fact` top priority in this stage's preferences, so the next
        solve picks an answer set containing it (ties still resolved by
        solver order - see `PreferenceExplanation.tie`)."""
        getattr(self, f"{category}_preferences").insert(0, fact)

    def add_preference(self, category: str, preference: str) -> None:
        """Add `preference` (an atom, e.g. `dailygoal(4,exercising)` or
        `-dailyaction(6,tv)`) as this stage's top priority. Preferences only
        rank answer sets, so unlike rules they can't make a week
        inconsistent."""
        preference = preference.strip()
        try:
            clingo.parse_term(preference)
        except RuntimeError as error:
            raise InvalidRule(f"`{preference}` is not a valid preference.") from error
        if preference in getattr(self, f"{category}_preferences"):
            raise InvalidRule(f"\"{verbalize_preference(preference)}\" is already a preference.")
        self.prefer(category, preference)

    def remove_preference(self, category: str, preference: str) -> None:
        getattr(self, f"{category}_preferences").remove(preference)

    def move_preference(self, category: str, preference: str, offset: int) -> None:
        """Move `preference` `offset` places down the priority list (negative
        = up), stopping at either end."""
        preferences = getattr(self, f"{category}_preferences")
        index = preferences.index(preference)
        target = max(0, min(len(preferences) - 1, index + offset))
        preferences.insert(target, preferences.pop(index))

    # -- Editing the fact base -------------------------------------------

    def remove_fact(self, category: str, fact: str) -> None:
        getattr(self, f"{category}_facts").remove(fact)

    def add_fact(self, category: str, fact: str) -> None:
        """Add a fact, after checking it does not contradict the existing
        fact base. On failure, `Inconsistent.report` carries a
        `ConflictReport`: why it failed, and every fact/rule (including the
        proposed fact itself) whose removal would resolve it - see
        `_report_direct_conflict` and `_report_deep_conflict`."""
        negation = clingo.parse_term(_negate(fact))
        trial_facts = {
            "context": list(self.context_facts),
            "goal": list(self.goal_facts),
            "action": list(self.action_facts),
        }
        trial_facts[category].append(fact)

        baseline = self._solve_knowledge_base()
        if baseline and negation in baseline[0]:
            report = self._report_direct_conflict(category, fact, negation, trial_facts)
            raise Inconsistent(report.message, report)

        program = self._knowledge_base_program(**{
            f"{key}_facts": value for key, value in trial_facts.items()
        })
        if solve(self._hard_rules_text(), program):
            getattr(self, f"{category}_facts").append(fact)
            return

        report = self._report_deep_conflict(ProposedFact(category, fact), trial_facts, program)
        raise Inconsistent(report.message, report)

    def _report_direct_conflict(
        self,
        category: str,
        fact: str,
        negation: clingo.Symbol,
        trial_facts: dict[str, list[str]],
    ) -> ConflictReport:
        """`negation` is already true before `fact` is even added: point to
        the explicit fact or hard-knowledge rule responsible, offering it
        (and abandoning `fact`) as resolution options. Also runs the same
        `_find_conflicting_facts` search `_report_deep_conflict` uses, so a
        fact that merely satisfies the responsible rule's body (e.g. the
        day's energy level triggering a `-dailygoal(D,exercising)` rule) is
        offered for removal too, not just the rule itself."""
        options: list[ConflictOption] = [ProposedFact(category, fact)]

        for existing_category in ("context", "goal", "action"):
            for existing in getattr(self, f"{existing_category}_facts"):
                if clingo.parse_term(existing) == negation:
                    options.append(RemovableFact(existing_category, existing))
                    return ConflictReport(
                        message=(
                            f"\"{verbalize_atom(fact)}\" contradicts the existing fact "
                            f"\"{describe_atom(existing)}\"."
                        ),
                        options=options,
                    )

        culprits = self._find_conflicting_facts((category, fact), trial_facts)
        options.extend(culprits)
        caused_by = (
            f" Caused by: {_describe_facts(c.fact for c in culprits)}." if culprits else ""
        )

        rule = self._find_rule_for(negation)
        if rule is not None:
            options.append(RemovableRule(rule))
            message = (
                f"\"{verbalize_atom(fact)}\" contradicts the rule \"{describe_rule(rule)}\", "
                f"which already derives that {describe_atom(negation)}.{caused_by}"
            )
            legend = self.describe_rule_variables(rule, negation)
            if legend:
                message += f"\n        {legend}"
            return ConflictReport(message=message, options=list(dict.fromkeys(options)))

        return ConflictReport(
            message=(
                f"\"{verbalize_atom(fact)}\" contradicts the fact that "
                f"{describe_atom(negation)}, which already holds in the knowledge base.{caused_by}"
            ),
            options=list(dict.fromkeys(options)),
        )

    def _report_deep_conflict(
        self,
        proposed: ProposedFact | ProposedRule,
        trial_facts: dict[str, list[str]],
        program: str,
    ) -> ConflictReport:
        """Explain a contradiction that only appears once `proposed` (a
        fact, already in `trial_facts`, or a hard rule, already in the rule
        lists) combines with the rest of the knowledge base: which existing
        fact(s) are (at least partly) responsible
        (`_find_conflicting_facts`), and which ground atom ends up derived
        both true and classically false, along with the rule deriving each
        side (`_find_contradictions` / `_find_rule_for`) - all offered as
        resolution options, alongside abandoning `proposed` itself. Only one
        example is written out for each combination of deriving rules, and
        marked as an example if it stands for several clashes."""
        lines = []
        options: list[ConflictOption] = [proposed]

        if isinstance(proposed, ProposedFact):
            subject = f"\"{verbalize_atom(proposed.fact)}\""
            skip = (proposed.category, proposed.fact)
        else:
            subject = f"the rule \"{describe_rule(proposed.rule)}\""
            skip = None

        culprits = self._find_conflicting_facts(skip, trial_facts)
        if culprits:
            lines.append(
                f"Adding {subject} conflicts with: "
                f"{_describe_facts(f.fact for f in culprits)}."
            )
            options.extend(culprits)
        else:
            lines.append(
                f"Adding {subject} makes the knowledge base contradictory "
                "(the conflict only appears when several existing facts combine)."
            )

        # Clashes between the same two rules are the same underlying
        # conflict (e.g. on several days), so only the first is written out.
        # Maps (rule for the positive side, rule for the negative side) to
        # those clashing pairs; a side is None if no single rule derives it.
        groups: dict[tuple, list[tuple[clingo.Symbol, clingo.Symbol]]] = {}
        for pair in sorted(self._find_contradictions(program), key=_by_day):
            rules = tuple(self._find_rule_for(target, program) for target in pair)
            groups.setdefault(rules, []).append(pair)

        for rules, pairs in groups.items():
            positive, negative = pairs[0]
            lines.append("")
            if len(pairs) > 1:
                lines.append(
                    "This is just one example of the underlying conflict: the same "
                    "rules also clash in other cases."
                )
            lines.append(
                f"Both \"{describe_atom(positive)}\" and \"{describe_atom(negative)}\" "
                "end up derivable:"
            )
            for target, rule in zip((positive, negative), rules):
                if rule is not None:
                    lines.append(
                        f"\n\"{verbalize_atom(target)}\" follows from\n    "
                        f"\"{describe_rule((rule[0].strip(), rule[1]))}\""
                    )
                    legend = self.describe_rule_variables(rule, target)
                    if legend:
                        lines.append(f"        {legend}")
                    # The new rule isn't stored: abandoning it is the
                    # `ProposedRule` option already in the list.
                    if not (isinstance(proposed, ProposedRule) and rule == proposed.rule):
                        options.append(RemovableRule(rule))

        # De-duplicate while preserving order (the same rule can derive more
        # than one clashing pair).
        options = list(dict.fromkeys(options))
        return ConflictReport(message="\n".join(lines), options=options)

    # -- Diagnosing a contradiction: which ground atom clashes, and which --
    # -- rule derives each side of it. ---------------------------------------
    #
    # Renaming every classically negated atom (`-p(...)`), in heads and
    # bodies alike, to a fresh, unnegated predicate (`neg__p(...)`) leaves
    # no classical negation to clash. As long as the hard rules use no
    # default negation (`not`) - true of the built-in ones, though a rule
    # the user added via `add_rule` could break this - that's a plain
    # stratified Datalog program with exactly one answer set, even over
    # facts that are contradictory under the real rules. This rewrite is
    # only ever used to build a disposable copy of the rules for one
    # throwaway diagnostic solve; the live rule lists are never touched.

    def _rewrite_diagnostic(self, rules: list[tuple[str, str]]) -> list[tuple[str, str]]:
        rewritten = []
        for head, body in rules:
            rewritten.append((_rename_negated(head), _rename_negated(body)))
        return rewritten

    def _diagnostic_hard_rules(self) -> list[tuple[str, str]]:
        return self._rewrite_diagnostic(self.hard_rules)

    @staticmethod
    def _diagnostic_symbol(symbol: clingo.Symbol) -> clingo.Symbol:
        if symbol.positive:
            return symbol
        return clingo.Function(_NEG_PREFIX + symbol.name, symbol.arguments)

    def _find_rule_for(
        self, target: clingo.Symbol, program: str | None = None
    ) -> tuple[str, str] | None:
        """Find a hard-knowledge rule that derives `target` from `program`'s
        facts (defaults to the current knowledge base), by removing
        candidate rules from a negation-free diagnostic rewrite one at a
        time and checking whether the (rewritten) target disappears. Using
        the rewrite keeps this well-defined even when `program` is
        contradictory under the real rules - removing a rule from the
        actual rule set could leave it just as contradictory, which would
        make "target no longer derived" ambiguous with "still stuck"."""
        if program is None:
            program = self._knowledge_base_program()
        rules = self.hard_rules
        signature = ("-" if not target.positive else "") + target.name
        diagnostic_target = self._diagnostic_symbol(target)
        candidates = [
            rule for rule in rules if rule[0].replace(" ", "").split("(")[0] == signature
        ]
        for rule in candidates:
            reduced = [r for r in rules if r != rule]
            results = solve(render_rules(self._rewrite_diagnostic(reduced)), program)
            if not results or diagnostic_target not in results[0]:
                return rule
        return None

    def _find_contradictions(self, program: str) -> list[tuple[clingo.Symbol, clingo.Symbol]]:
        """Diagnose exactly which ground atoms are forced both true and
        classically false by the hard rules over `program`'s facts
        (`program` is assumed to be contradictory under the real rules).
        Returns (positive, negative) symbol pairs."""
        results = solve(render_rules(self._diagnostic_hard_rules()), program)
        if not results:
            return []
        model = results[0]
        pairs = []
        for symbol in model.symbols:
            if symbol.name.startswith(_NEG_PREFIX):
                positive = clingo.Function(symbol.name[len(_NEG_PREFIX):], symbol.arguments)
                if positive in model:
                    negative = clingo.Function(positive.name, positive.arguments, False)
                    pairs.append((positive, negative))
        return pairs

    def _find_conflicting_facts(
        self, proposed: tuple[str, str] | None, trial_facts: dict[str, list[str]]
    ) -> list[RemovableFact]:
        """Facts in `trial_facts` that, individually removed, would let the
        proposal be added without contradiction - i.e. each one is (at least
        partly) responsible for the conflict. `proposed` is the
        (category, fact) just added to `trial_facts`, which is never itself
        a candidate; None when the proposal is a rule (already in the rule
        lists), where every fact is a candidate."""
        hard_rules = self._hard_rules_text()
        culprits = []
        for existing_category, facts in trial_facts.items():
            for existing in facts:
                if proposed == (existing_category, existing):
                    continue
                trial = {key: list(value) for key, value in trial_facts.items()}
                trial[existing_category].remove(existing)
                program = self._knowledge_base_program(**{
                    f"{key}_facts": value for key, value in trial.items()
                })
                if solve(hard_rules, program):
                    culprits.append(RemovableFact(existing_category, existing))
        return culprits
