"""Where rule selection happens, declared once so it can be checked.

`rules.json` is only worth maintaining if the planner reads what it says. Three
things can go wrong quietly, and all three had:

* a rule names a `where` key no selector examines, so it is never chosen;
* a rule carries an extra key the selector ignores, so it matches more broadly
  than it reads;
* a rule names a value no asset ever carries, so it matches nothing.

None of those is visible at the call site, because selection used to be an
inline lambda per site. A checker could only find them by declaring the
criteria a second time, somewhere else -- and a second declaration drifts from
the first, which is how the problem started.

So selection goes through `Selector`. It performs the match *and* is the
statement of what the match looks at. `migrate_apim.compile` reads `REGISTRY`,
so the contract it checks is the one the planner actually runs; there is no
second copy to fall out of step.

A selector `governs` a rule when the rule selects the same inventory path, its
`where` keys are a subset of the ones the selector examines, and every literal
it constrains is one the selector accepts. Subset rather than equality: a rule
may legitimately pin fewer keys. What it may not do is pin *more*, because the
surplus would be silently ignored.

A `where` predicate takes one of three forms and no others -- `key: value` for
equals, `key: [a, b]` for one of, `key: {"nonEmpty": bool}` for non-empty or
empty. `compile` rejects anything else. Three is what the thirty-nine rules
need; a fourth would start `where` down the road to a query language, and a
predicate that needs `contains` or `matches` belongs in code where it can say
why.

The third form was `present`, which reads as "the key exists" -- the one thing
it does not test. It is truthiness: `[]`, `""` and `0` are all empty. That
distinction is load-bearing on `inferenceRoutes`, where an empty list is a
model declaring it serves no route and so a real decision, while null means the
dialect could not be read and is filtered out before any predicate runs. Read
as a null check, `{"nonEmpty": false}` would stop matching the empty list and a
model that serves nothing would register as though it served something.

A fourth thing can go wrong, one layer in: the rule is selected, and then a
*field* of it is never looked at. That is the same defect as an unreadable
`where` key -- something written expecting an effect it does not have -- so it
is answered the same way. A selector also declares what it `reads`, and the site
that reads a field is the site that declares it. The declaration is worth no
more than its narrowness: a site that claims to read `options` while writing its
own list satisfies the check and keeps the decision in the code.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

# Every selection site in the planner, in declaration order. Populated at import
# time by the modules that declare selectors; `compile` imports those modules to
# fill it.
REGISTRY: list["Selector"] = []

Rule = dict[str, Any]


# Keys every rule carries that are not a field of the rule's own vocabulary:
# the ones that say how the rule is selected or how to refer to it, and `note`,
# which is addressed to whoever reads the file. None is expected to be consumed
# by a selection site. `id` names the rule for diagnostics and for saying which
# rules contributed to a combined decision; it decides nothing.
STRUCTURAL_KEYS = ("id", "selects", "where", "fallback", "note")

# How conservative a proposal is, most first. When several rules contribute a
# proposal, the combination takes the safest of them: a decision assembled from
# more than one rule should not be bolder than any single rule that made it.
# A proposal outside this list ranks after all of them, ties broken by file
# order -- it is a tiebreak and not a claim that the first rule is righter.
PROPOSAL_CONSERVATISM = ("block", "retain-in-apim", "compensate", "accept")


# Hashing is off because `values` is a Mapping, so the hash a frozen dataclass
# would generate raises TypeError the first time anyone puts a selector in a set.
# Identity is the right comparison anyway: two sites that read the same keys are
# still two sites.
@dataclass(frozen=True, eq=False)
class Selector:
    """One rule-selection site: the criteria it dispatches on, and what it reads."""

    section: str
    """Which top-level list of rules.json this reads: assets, structural, policies."""

    selects: str
    """Where the object this site judges lives, as a path into the inventory,
    with `[]` for "each of these": `assets.models[].endpoints.surface`.

    It used to be a label for the decision site -- `publishedSurface`, which
    exists nowhere in the inventory -- so neither half of a rule could be
    checked against anything a reader can open. A path can: take it, open the
    inventory, see the object the `where` keys are predicates on.
    """

    keys: tuple[str, ...]
    """The `where` keys this site examines. Anything else on a rule is ignored.

    Each names a field of the object `selects` points at, so `selects` plus the
    key is the path `compile` checks against inventory.schema.json. That used
    to need an alias table per site, mapping an invented key back to the real
    field; the path is the field now.
    """

    values: Mapping[str, tuple[str, ...]]
    """Accepted literals per key. A key absent here, or mapped to (), is unconstrained."""

    site: str
    """Where the selection happens, for diagnostics: "plan._mcp"."""

    reads: tuple[str, ...] = ()
    """The rule fields this site consumes once it has chosen a rule.

    Declared for the same reason `keys` is. A field no site reads is a field
    somebody wrote expecting an effect it does not have, and the only way to
    know is to ask the sites. `compile` warns about any field outside the union
    of this across a rule's governing sites, so the list that decides it lives
    where the reading happens rather than in the checker.
    """

    fallback: bool = False
    """Whether this site chooses the rule that answers when nothing else did.

    A fallback is not a predicate, and writing it as one -- `anyElement: true` --
    made it look like a field of the subject. A site either selects fallbacks or
    it does not, and the two never choose each other's rules.
    """

    computed: tuple[str, ...] = ()
    """The `where` keys the planner works out rather than reads off the record.

    A fragment's `disposition` is the only one: no document carries it, because
    it is what this migration makes of the fragment -- dissolved, conditional,
    split across sections, unreferenced, unresolved. Named here so the path
    check knows there is no field to check it against, rather than skipping
    every key that happens to fail.
    """

    def governs(self, rule: Rule) -> bool:
        """Whether this site could ever choose `rule`."""
        if rule.get("selects") != self.selects:
            return False
        if bool(rule.get("fallback")) != self.fallback:
            return False
        where = rule.get("where") or {}
        if set(where) - set(self.keys):
            return False
        for key, permitted in self.values.items():
            if key not in where or not permitted:
                continue
            if not all(alt in permitted for alt in literals(where[key])):
                return False
        return True

    def all(self, rules: list[Rule], **criteria: Any) -> list[Rule]:
        """Every governed rule whose `where` holds, in file order.

        There is no "first". A rule applies when every predicate it pins holds
        for the subject, and a rule that pins nothing about a field says nothing
        about it -- so several rules can apply to one subject and all of them do.

        A criterion is the value read off the record; which of the three forms
        the rule wrote it as is the rule's business. That is what lets
        `unpublishableCount` be asked once and answered by `{"nonEmpty": true}`,
        where the caller used to have to compute `hasUnpublishable` itself and
        the rule had to carry a key no record has.
        """
        return [
            rule for rule in rules
            if self.governs(rule) and holds_all(rule.get("where") or {}, criteria)
        ]

    def decide(self, rules: list[Rule], **criteria: Any) -> Rule:
        """The decision every applicable rule makes together, or `{}` for none.

        The one call a site makes. Collecting and combining are separate
        functions so `compile` can ask what matched without asking what it adds
        up to, but no planner site has a reason to see them apart.
        """
        return combine(self.all(rules, **criteria))


def selector(
    section: str,
    *,
    selects: str,
    site: str,
    keys: tuple[str, ...] = (),
    values: Mapping[str, tuple[str, ...]] | None = None,
    reads: tuple[str, ...] = (),
    fallback: bool = False,
    computed: tuple[str, ...] = (),
) -> Selector:
    """Declare a selection site and register it."""
    entry = Selector(
        section=section, selects=selects, keys=keys, values=values or {}, site=site,
        reads=reads, fallback=fallback, computed=computed,
    )
    REGISTRY.append(entry)
    return entry


def holds_all(where: Mapping[str, Any], criteria: Mapping[str, Any]) -> bool:
    """Whether every predicate the rule pins holds for the subject.

    Driven by the rule's keys, not the caller's. A rule that pins nothing about
    a field makes no claim about it and is not narrowed by it, which is what
    lets two rules apply to one subject and both be right.

    This used to be driven by the criteria instead, so a key the rule left out
    was compared against `None` and the rule matched only a subject carrying
    nothing there. That made omission a negative claim -- the general catalogue
    rule could not match a provider whose source a specific rule also named --
    and it was how the file emulated specificity without saying so. Collecting
    every applicable rule is the thing that replaces it.
    """
    return all(holds(predicate, criteria.get(key)) for key, predicate in where.items())


def holds(predicate: Any, value: Any) -> bool:
    """One predicate against one value, in whichever of the three forms it took."""
    if isinstance(predicate, dict):
        return bool(value) is bool(predicate.get("nonEmpty"))
    if isinstance(predicate, list):
        return value in predicate
    return predicate == value


def combine_verdicts(verdicts: Iterable[str]) -> str:
    """What several rules say together about whether a subject maps.

    `notApplicable` is dropped before the question is asked: plumbing claims
    nothing, so it cannot outvote a rule that does. What is left decides:

    * nothing          -> `notApplicable`, because only plumbing matched
    * one verdict      -> that verdict, which is the ordinary single-rule case
    * more than one    -> `partial`

    The last line is the whole model. A rule saying a thing maps and another
    saying some property of it does not are both true, and what they describe
    together is native support with gaps -- which is what `partial` means. It
    is commutative and associative, so there is no first rule and no order to
    get wrong.

    `handled` is phase-2 vocabulary that has not been retired yet. Alone it
    passes through; mixed with anything it reads as `partial` like any other
    disagreement, which is the honest answer while it still exists.
    """
    distinct = {verdict for verdict in verdicts if verdict and verdict != "notApplicable"}
    if not distinct:
        return "notApplicable"
    if len(distinct) == 1:
        return next(iter(distinct))
    return "partial"


def _first_set(rules: list[Rule], key: str) -> Any:
    """The first value some rule gives `key`, in file order.

    For the fields where disagreement is a contradiction rather than a sum --
    `capabilityId` and `target` name the command that builds the object, and a
    subject has one. `compile` reports two rules that name different ones; this
    stays deterministic rather than guessing which is right.
    """
    for rule in rules:
        if rule.get(key) is not None:
            return rule[key]
    return None


def combine(rules: list[Rule]) -> Rule:
    """One decision from every rule that applies. Order-independent.

    Field by field: the verdict follows `combine_verdicts`; options are the
    union, because a choice any applicable rule offers is a choice that exists;
    the proposal is the most conservative offered, because a decision assembled
    from several rules should not be bolder than any of them; rationales
    concatenate so the item says every reason it holds. `blocking` is an OR --
    one rule insisting is enough.

    Returns `{}` for no rules so sites can keep reading `rule.get(...)` with
    their own defaults, which is what they did when selection could miss.
    """
    if not rules:
        return {}
    if len(rules) == 1:
        # Not an optimisation: the single-rule case must come back *as written*,
        # keys and all, or every subject in the golden moves the day this lands
        # for reasons that have nothing to do with combining.
        return dict(rules[0])

    verdict = combine_verdicts(rule.get("verdict") for rule in rules)
    governing = [rule for rule in rules if rule.get("verdict") == verdict] or list(rules)

    options: list[Any] = []
    seen: set[str] = set()
    for rule in rules:
        for option in rule.get("options") or []:
            value = option["value"] if isinstance(option, dict) else option
            if value and value not in seen:
                seen.add(value)
                options.append(option)

    proposals = [rule["proposal"] for rule in governing if rule.get("proposal")]

    def conservatism(proposal: str) -> int:
        order = PROPOSAL_CONSERVATISM
        return order.index(proposal) if proposal in order else len(order)

    rationales = [rule["rationale"] for rule in rules if rule.get("rationale")]
    answers = [rule.get("answer") for rule in rules if rule.get("answer")]

    combined: Rule = {"verdict": verdict}
    if answers:
        # `supply` subsumes `choose`: a decision that needs data named is not
        # answered by picking from a list, whatever else also applies.
        combined["answer"] = "supply" if "supply" in answers else answers[0]
    if options:
        combined["options"] = options
    if proposals:
        combined["proposal"] = min(proposals, key=conservatism)
    if rationales:
        combined["rationale"] = " ".join(rationales)
    if any(rule.get("blocking") for rule in rules):
        combined["blocking"] = True
    for key in ("capabilityId", "target", "carriedBy", "uncarried",
                "partial", "partialWhen"):
        value = _first_set(rules, key)
        if value is not None:
            combined[key] = value
    batched = [item for rule in rules for item in (rule.get("batchOn") or [])]
    if batched:
        combined["batchOn"] = sorted(set(batched))
    elif any("batchOn" in rule for rule in rules):
        combined["batchOn"] = []
    return combined


def literals(predicate: Any) -> tuple[Any, ...]:
    """The literals a predicate names, for the checks that compare against a
    vocabulary. A presence test names none."""
    if isinstance(predicate, dict):
        return ()
    return tuple(predicate) if isinstance(predicate, list) else (predicate,)


def governing(rule: Rule, section: str) -> list[Selector]:
    """Every registered site that could choose `rule`."""
    return [s for s in REGISTRY if s.section == section and s.governs(rule)]


def fields_read(rule: Rule, section: str) -> set[str]:
    """Every field of `rule` that some site able to choose it would consume.

    The union across governing sites, not the intersection: a rule reachable
    from two sites is read by whichever one chose it, so a field either of them
    takes is a field with an effect.
    """
    return {field for site in governing(rule, section) for field in site.reads}
