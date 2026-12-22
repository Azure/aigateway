"""Check that a capability catalog and its rules are executable.

The catalog is a claim about one `az aigateway` release: these commands exist,
they take these options. The rules are a claim about the planner: these shapes
map to those capabilities. Both claims used to be unverifiable, and both were
wrong -- the catalog declared `az aigateway mcp import`, which exists in no
release, and `model-provider import --foundry`, where the flag is
`--foundry-resource-id`; the rules carried eight entries no selection site
could ever choose, five of them matching on keys no collector emits.

Neither defect could fail a test. The suite injects a probe, so a fabricated
command answers whatever the fake says, and a rule nobody selects is a rule
nobody notices.

This module decides both questions without an Azure CLI and without a network,
by compiling the two data files against a *snapshot* of a real CLI release
(`capabilities/cli-surface-<version>.json`, written by
`scripts/azcli_aigw_export.py`). The snapshot carries the wheel digest, and the
catalog carries the same digest in `cliEvidence`, so a snapshot cannot be
silently paired with a release it did not come from. Offline here, authoritative
there, and the digest is the join.

Diagnostics accumulate rather than raising, so one run reports everything wrong
instead of the first thing wrong.
"""

from __future__ import annotations

import itertools
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import collect as collect_mod
from . import dispatch
from .capability import (
    CAPABILITIES_DIR,
    DEFAULT_CATALOG,
    POLICY_FALLBACK,
    resolve_policy_rules,
)
from .policy import FAMILIES, family_of

# Importing these registers every selection site in dispatch.REGISTRY. The
# import is the point: the contract checked below is the one the planner runs.
from . import plan as _plan  # imported for its selector declarations, and for the vocabularies below

ERROR = "error"
WARNING = "warning"
# Neither a defect nor a risk: something true about the contract that the
# reader may want to act on. A newer release existing does not make the
# catalog wrong about the one it documents, so calling it a warning asked CI
# to report a problem that is not there -- and `--strict` would have failed
# on it. Printed, counted separately, never fatal.
SUGGESTION = "suggestion"


@dataclass(frozen=True)
class Diagnostic:
    severity: str
    check: str
    message: str

    def __str__(self) -> str:
        return f"{self.severity}: [{self.check}] {self.message}"


class Compilation:
    """The diagnostics from one compile, and whether it passed."""

    def __init__(self) -> None:
        self.diagnostics: list[Diagnostic] = []
        # What each check actually covered. A compile that only speaks up when
        # something is wrong leaves the reader of a green run guessing whether
        # it checked anything at all, or silently skipped the half that
        # mattered -- which is how the catalog shipped a command that existed
        # in no release, through a green suite.
        self.covered: list[str] = []

    def cover(self, what: str) -> None:
        self.covered.append(what)

    def error(self, check: str, message: str) -> None:
        self.diagnostics.append(Diagnostic(ERROR, check, message))

    def warn(self, check: str, message: str) -> None:
        self.diagnostics.append(Diagnostic(WARNING, check, message))

    def suggest(self, check: str, message: str) -> None:
        self.diagnostics.append(Diagnostic(SUGGESTION, check, message))

    @property
    def errors(self) -> list[Diagnostic]:
        return [d for d in self.diagnostics if d.severity == ERROR]

    @property
    def warnings(self) -> list[Diagnostic]:
        return [d for d in self.diagnostics if d.severity == WARNING]

    @property
    def suggestions(self) -> list[Diagnostic]:
        return [d for d in self.diagnostics if d.severity == SUGGESTION]

    def ok(self, *, strict: bool = False) -> bool:
        return not self.errors and not (strict and self.warnings)


# ----------------------------------------------------------- the catalog

# Options every command takes that name *which* resource is being addressed, not
# what to do to it. `apply` supplies them from the plan's target -- see
# `apply.Target.selectors` and the `--gateway-name`/`-n` pairs at each call site
# -- so the catalog has no reason to carry them, and a command requiring one is
# not evidence of anything missing.
IDENTITY_OPTIONS = frozenset({
    "subscription", "resource-group", "gateway-name", "name", "provider-name",
    "model-name", "model-provider", "tool-server-name", "api-key-name",
    "telemetry-exporter-name",
})


def check_capabilities(catalog: dict[str, Any], surface: dict[str, Any], out: Compilation) -> None:
    """Every declared command and option has to exist in the snapshot."""
    commands = surface.get("commands") or {}
    declared = catalog.get("capabilities") or []
    options = sum(len(c.get("options") or []) for c in declared)
    out.cover(
        f"{len(declared)} capabilities and {options} declared options against "
        f"{len(commands)} commands in the {surface.get('extensionVersion', '?')} surface"
    )
    for capability in catalog.get("capabilities") or []:
        cid = capability.get("id", "<unnamed>")
        for field in ("command", "read"):
            path = " ".join(capability.get(field) or [])
            if not path:
                continue
            if path not in commands:
                out.error(
                    "command-exists",
                    f"{cid}: `az aigateway {path}` ({field}) is not in the "
                    f"{surface.get('extensionVersion', '?')} surface",
                )
        path = " ".join(capability.get("command") or [])
        available = set((commands.get(path) or {}).get("options") or [])
        if path not in commands:
            continue
        # The other direction, and the one the snapshot used to record for
        # nobody: an option the CLI *insists* on. Leave it out of the catalog
        # and the command is built without it and rejected at run time, which
        # is a thing to learn offline rather than mid-migration.
        insisted = set((commands.get(path) or {}).get("required") or [])
        unmet = sorted(insisted - IDENTITY_OPTIONS - set(capability.get("required") or []))
        if unmet:
            out.error(
                "cli-required-option-declared",
                f"{cid}: `az aigateway {path}` requires {['--' + o for o in unmet]}, "
                f"which the catalog does not mark required, so the command is built without it",
            )
        for option in capability.get("required") or []:
            if option not in available:
                out.error(
                    "required-option-exists",
                    f"{cid}: `az aigateway {path}` exposes no --{option}, "
                    f"which the catalog marks required",
                )
        for option in capability.get("options") or []:
            if option not in available:
                out.error(
                    "option-exists",
                    f"{cid}: `az aigateway {path}` exposes no --{option}",
                )
        missing = set(capability.get("required") or []) - set(capability.get("options") or [])
        if missing:
            out.error(
                "required-subset-of-options",
                f"{cid}: required {sorted(missing)} not listed in its options",
            )


_SERVICE_ONLY_AUTHORING = frozenset({"armOnly", "portalOnly"})


def check_service_only(catalog: dict[str, Any], out: Compilation) -> None:
    """Every `serviceOnly` entry says how it was established and what is missing.

    An entry tells the planner the gateway can do something the CLI cannot
    author, so it is only as good as its evidence. Each has to name the CLI gap,
    the evidence, and how it is authored instead; one that gives no target
    property and no shape or values to write there cannot be authored from what
    it records, and has to say so in `incomplete` rather than read as a recipe.
    The schema holds the shape; this holds the content, and runs without
    `jsonschema` installed.
    """
    entries = catalog.get("serviceOnly") or []
    out.cover(f"{len(entries)} serviceOnly entries for evidence, CLI gap, authoring and completeness")
    unsupported = set(catalog.get("unsupported") or [])
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            out.error("service-only-entry", f"serviceOnly[{index}] is not an object")
            continue
        eid = entry.get("id") or f"serviceOnly[{index}]"
        if eid in seen:
            out.error("service-only-entry", f"{eid}: listed more than once")
        seen.add(eid)
        if eid in unsupported:
            out.error(
                "service-only-entry",
                f"{eid}: is also `unsupported`. One means the workload moves by hand, the "
                "other that it cannot move; an entry cannot be both.",
            )
        for field in ("evidence", "cliGap"):
            value = entry.get(field)
            if not isinstance(value, str) or not value.strip():
                out.error("service-only-entry", f"{eid}: has no {field}")
        if entry.get("authoring") not in _SERVICE_ONLY_AUTHORING:
            out.error(
                "service-only-entry",
                f"{eid}: authoring is {entry.get('authoring')!r}, not one of "
                f"{sorted(_SERVICE_ONLY_AUTHORING)}",
            )
        if "incomplete" in entry:
            value = entry["incomplete"]
            if not isinstance(value, str) or not value.strip():
                out.error("service-only-entry", f"{eid}: incomplete is present but says nothing")
        elif not entry.get("property") or not (entry.get("values") or entry.get("shape")):
            out.error(
                "service-only-entry",
                f"{eid}: records no property with values or a shape to author, and does not "
                "say what is missing in `incomplete`",
            )


# -------------------------------------------------------------- the pins

_PIN = re.compile(r"1\.0\.0b\d+")
_VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)b(\d+)$")


def release_order(version: str) -> tuple[int, ...] | None:
    """A sortable key for `1.0.0b31`, or None if that is not what this is."""
    found = _VERSION.match(version.strip())
    return tuple(int(part) for part in found.groups()) if found else None


def check_release_pin(catalog: dict[str, Any], releases: str, out: Compilation) -> None:
    """Whether the catalog still documents the newest CLI release there is.

    Asked here, offline, against tag names the caller supplies, rather than from
    the CLI's own release pipeline: a gateway release is not this tool's build to
    fail, and the signal that matters -- "the table you are about to edit
    describes an older CLI" -- is most useful to whoever is editing it.

    The cost is that it is only asked when somebody touches this tool. A pin can
    sit stale between visits; what it cannot do is be stale while being worked on.

    `releases` may be one version or every tag there is, whitespace separated.
    Taking the whole list and picking the newest here keeps the answer off git's
    `--sort=v:refname`, which orders `1.0.0b100` against `1.0.0b99` by rules of
    its own that this does not have to depend on.
    """
    documented = (catalog.get("cliEvidence") or {}).get("documentedVersion") or ""
    candidates = [tag.strip().removeprefix("cli-v") for tag in releases.split()]
    candidates = [tag for tag in candidates if tag]
    if not candidates:
        return

    out.cover(f"{documented} against {len(candidates)} published release(s)")

    here = release_order(documented)
    ordered = [(release_order(tag), tag) for tag in candidates]
    comparable = [(order, tag) for order, tag in ordered if order is not None]
    if here is None or not comparable:
        unreadable = documented if here is None else ", ".join(sorted(candidates))
        out.warn(
            "release-pin",
            f"cannot tell whether the catalog is current: {unreadable!r} is not an "
            f"X.Y.ZbN version, so there is nothing to compare {documented!r} against",
        )
        return

    there, newest = max(comparable)
    if there > here:
        # A suggestion, not a warning. Nothing is wrong: the catalog is a claim
        # about one release, verified against that release, and a newer one
        # shipping does not make it false. Reporting it as a warning asked CI
        # to show a problem that is not there, and `--strict` would then have
        # failed on somebody else's release. What it is, is the moment to
        # consider adopting -- said to whoever is already editing the table.
        out.suggest(
            "release-pin",
            f"the catalog documents {documented} but {newest} has been released. "
            f"Adopt it with `python scripts/azcli_aigw_apply.py --version {newest}`, "
            f"which re-exports the surface, re-pins cliEvidence, renames the catalog, "
            f"and repoints rules.json.",
        )
    elif there < here:
        # A legitimate state while a release candidate is being prepared, and
        # worth saying out loud anyway: until the tag exists there is no
        # published wheel to check the snapshot against, so the one claim this
        # whole arrangement rests on is the one claim currently unverifiable.
        out.warn(
            "release-pin",
            f"the catalog documents {documented}, which is newer than {newest}, the newest "
            f"published release. the export job cannot verify the snapshot until that "
            f"release is tagged and its wheel published.",
        )


def check_pins(
    catalog: dict[str, Any],
    catalog_path: Path,
    rules: dict[str, Any],
    surface: dict[str, Any],
    out: Compilation,
) -> None:
    """One release, named the same way everywhere it is named.

    The version and digest are repeated across the catalog, the rules and the
    snapshot. Nothing used to tie them together, and they drifted: a catalog
    called `aigateway-1.0.0b26.json` whose own evidence said `1.0.0b30`, and a
    `DEFAULT_CATALOG` naming a file deleted two releases earlier, which stopped
    `plan` dead.

    `cli/` is not among them. Those installers are the CLI's own artifact and
    move when it releases; holding the catalog to them would make the newest
    release the only one it could pin, so every run would validate against
    latest. The catalog says which release to install, not the other way round.
    """
    evidence = catalog.get("cliEvidence") or {}
    version = evidence.get("documentedVersion")
    digest = evidence.get("wheelSha256")
    out.cover(
        f"{version} and its wheel digest agree across the catalog filename, "
        f"cliEvidence, the snapshot and rules targetCapabilities"
    )

    if surface.get("wheelSha256") != digest:
        out.error(
            "snapshot-matches-catalog",
            f"the surface snapshot is for wheel {surface.get('wheelSha256', '?')[:16]}… but the "
            f"catalog documents {str(digest)[:16]}…; the snapshot is not of this release",
        )
    if surface.get("extensionVersion") != version:
        out.error(
            "snapshot-matches-catalog",
            f"the surface snapshot is version {surface.get('extensionVersion')!r}, "
            f"the catalog documents {version!r}",
        )

    expected_stem = f"aigateway-{version}"
    if catalog_path.stem != expected_stem:
        out.error(
            "catalog-filename",
            f"the catalog is {catalog_path.name} but documents {version}; "
            f"it should be {expected_stem}.json",
        )
    if rules.get("targetCapabilities") != catalog_path.stem:
        out.error(
            "rules-target-catalog",
            f"rules.json targets {rules.get('targetCapabilities')!r}, "
            f"the catalog loaded is {catalog_path.stem!r}",
        )

    default = CAPABILITIES_DIR / DEFAULT_CATALOG
    if not default.is_file():
        out.error(
            "default-catalog-resolves",
            f"DEFAULT_CATALOG is {DEFAULT_CATALOG!r}, which is not in {CAPABILITIES_DIR}. "
            f"Every entry point that does not pass --capabilities falls back to it, so this "
            f"stops `plan` outright. Present: "
            f"{sorted(p.name for p in CAPABILITIES_DIR.iterdir())}",
        )


# --------------------------------------------------------------- the rules

# Sections whose rules are chosen through a registered selector.
_SELECTED_SECTIONS = ("assets", "structural", "policies")


def check_rules(catalog: dict[str, Any], rules: dict[str, Any], out: Compilation) -> None:
    capabilities = {c.get("id") for c in catalog.get("capabilities") or []}
    counted = sum(len(rules.get(section) or []) for section in _SELECTED_SECTIONS)
    out.cover(
        f"{counted} rules across {', '.join(_SELECTED_SECTIONS)}: each selectable, "
        f"every field read by a site that can select it, none ambiguous"
    )

    for section in _SELECTED_SECTIONS:
        for rule in rules.get(section) or []:
            label = f"{section} {_rule_label(rule)}"
            governing = dispatch.governing(rule, section)

            if not governing:
                _explain_unreachable(rule, section, label, out)

            capability_id = rule.get("capabilityId")
            if capability_id and capability_id not in capabilities:
                out.error(
                    "rule-capability-exists",
                    f"{label}: names capability {capability_id!r}, which the catalog does not declare",
                )

            if rule.get("verdict") == "partial":
                options = _option_values(rule.get("options") or [])
                if not options:
                    out.error("partial-needs-options",
                              f"{label}: verdict is partial but it offers no options")
                elif rule.get("proposal") and rule["proposal"] not in options:
                    out.error(
                        "proposal-is-an-option",
                        f"{label}: proposes {rule['proposal']!r}, which is not among {options}",
                    )

            # Which fields have an effect is the selecting site's answer, not a
            # list kept here: a list kept here is a second declaration, and it
            # drifted. The denylist this replaces named `constraints` and
            # `toolDiscoveryGuidance` and missed `prerequisiteGuide`, the
            # telemetry rule's `options`, and `blocking`/`cannotAccept` -- all
            # equally unread, none of them remembered.
            #
            # Only asked of a rule something can select. For one nothing can,
            # every field is unread by construction, and saying so twenty times
            # buries the reachability error that is the actual problem.
            if governing:
                unread = (
                    set(rule) - dispatch.fields_read(rule, section)
                    - set(dispatch.STRUCTURAL_KEYS)
                )
                for field in sorted(unread):
                    out.warn(
                        "rule-field-unread",
                        f"{label}: carries {field!r}, which no site that can select this "
                        f"rule reads. Sites that can: {[s.site for s in governing]}",
                    )

    _check_combination(rules, out)
    _check_required_fields(rules, out)


def _option_values(options: list[Any]) -> list[str]:
    """The choices an options list offers, in either of the two shapes it uses.

    A bare string is the choice; an object carries the choice in `value` with
    what picking it costs alongside.
    """
    return [o["value"] if isinstance(o, dict) else o for o in options if o]



def _rule_label(rule: dict[str, Any]) -> str:
    """A rule named by how it is selected, for a diagnostic to point at."""
    shown = {k: v for k, v in rule.items() if k in ("selects", "where", "fallback")}
    return json.dumps(shown, sort_keys=True)


def _explain_unreachable(rule: dict[str, Any], section: str, label: str, out: Compilation) -> None:
    """Say *why* nothing can choose this rule, not merely that nothing can.

    "No site selects this" is true of a subject nothing decides about, of a
    bogus `where` value, and of an invented `where` key alike, and the fix is
    different each time. A rule whose keys a site does read but whose value it
    never compares against is a vocabulary problem; a rule naming a key no site
    reads is a different mistake; and a rule naming a subject no site has is the
    one this check gained when subjects became explicit.
    """
    where = rule.get("where") or {}
    sites = [s for s in dispatch.REGISTRY if s.selects == rule.get("selects")]
    if not sites:
        out.error(
            "rule-reachable",
            f"{label}: selects {rule.get('selects')!r}, which no selection site decides about. "
            f"Known paths: {', '.join(sorted({s.selects for s in dispatch.REGISTRY}))}.",
        )
        return
    key_compatible = [s for s in sites if not set(where) - set(s.keys)]

    if key_compatible:
        for selector in key_compatible:
            for key, permitted in selector.values.items():
                value = where.get(key)
                if key in where and permitted and value not in permitted:
                    out.error(
                        "match-value-known",
                        f"{label}: {selector.site} never compares {key} against {value!r}; "
                        f"it only ever sees {sorted(permitted)}",
                    )
        return

    readable = sorted({key for selector in sites for key in selector.keys})
    unknown = sorted(set(where) - set(readable))
    detail = (
        f"it matches on {unknown}, which no site deciding {rule.get('selects')!r} reads"
        if unknown
        else f"no site reads this combination of keys {sorted(where)}"
    )
    out.error(
        "rule-reachable",
        f"{label}: no selection site can ever choose this rule -- {detail}. "
        f"Sites read {readable}; they are {[s.site for s in sites]}",
    )


def check_fragment_dispositions(rules: dict[str, Any], out: Compilation) -> None:
    """Every case the planner can classify a fragment into must have a rule.

    `plan.FRAGMENT_DISPOSITIONS` is the vocabulary, declared where the
    classifying happens, so this is one list checked rather than two kept in
    step. The gap it closes is specific to a site that dispatches on a second
    match key: a `policyFragments` rule naming no disposition passes
    `Selector.governs` -- pinning fewer keys is allowed, and usually right --
    and is then never equal to any disposition the planner asks for. Reachable
    and unselectable at once, which is the shape of a rule nobody notices.
    """
    structural = rules.get("structural") or []
    out.cover(
        f"{len(_plan.FRAGMENT_DISPOSITIONS)} fragment dispositions the planner can classify: "
        f"each answered by a rule naming it"
    )
    seen: set[str] = set()
    for rule in structural:
        if rule.get("selects") != _plan.STRUCTURAL_POLICY_FRAGMENTS.selects:
            continue
        disposition = (rule.get("where") or {}).get("disposition")
        if disposition is None:
            out.error(
                "fragment-disposition",
                "a policy fragment rule names no disposition, so no selection site is ever equal "
                f"to it. Name one of: {', '.join(_plan.FRAGMENT_DISPOSITIONS)}.",
            )
            continue
        seen.add(disposition)
    missing = [name for name in _plan.FRAGMENT_DISPOSITIONS if name not in seen]
    if missing:
        out.error(
            "fragment-disposition",
            f"no rule answers for {', '.join(missing)}, which `plan._policy_fragments` can "
            "classify a fragment into. The item would carry no verdict and no rationale.",
        )


def check_policy_vocabulary(rules: dict[str, Any], out: Compilation) -> None:
    """Every policy element the collector can name must be answered deliberately.

    `policy.FAMILIES` is the vocabulary this tool classifies against: committed
    data, so the question is decidable here, offline, with no APIM to ask. The
    terminal rule answers for anything outside it, which is what keeps an
    unrecognised policy out of silence -- but it would equally answer for an
    element somebody simply never wrote a rule for, and then the safety net
    becomes the mapping. Ten elements lived there, three of them carrying
    backend credentials.

    So the net is held to its purpose: a known element reaching it is an error,
    and the fix is a rule of its own or a rule for its family.
    """
    policies = rules.get("policies") or []
    out.cover(
        f"{len(FAMILIES)} policy elements the collector classifies: each answered by a "
        f"rule of its own or a family rule, none left to the terminal rule"
    )

    terminal = next(
        (rule for rule in policies
         if POLICY_FALLBACK.governs(rule) and not (rule.get("where") or {})),
        None,
    )
    if terminal is None:
        out.error(
            "policy-terminal",
            "no rule answers an element every other rule passed over, so one outside the known "
            "vocabulary resolves to nothing and is dropped where it is classified. Add the "
            "terminal rule.",
        )
        return

    unanswered: dict[str, list[str]] = {}
    for name in sorted(FAMILIES):
        matched = resolve_policy_rules(policies, name, family=family_of(name),
                                       has_expression=False)
        if not matched or matched == [terminal]:
            unanswered.setdefault(family_of(name), []).append(name)

    for family, names in sorted(unanswered.items()):
        out.error(
            "policy-vocabulary",
            f"family {family!r}: {', '.join(names)} reach the terminal rule, which exists for "
            f"policies this catalog has never heard of. Give the family a rule, or each element "
            f"one of its own.",
        )


def check_partial_when_conditions(rules: dict[str, Any], rules_schema: dict[str, Any],
                                  out: Compilation) -> None:
    """Every `partialWhen` condition has to be one the planner implements.

    `partialWhen` was the one part of the rules vocabulary with two independent
    declarations and no join between them. The schema's `$defs.partialWhen`
    decides which condition names are *legal*; `plan._PARTIAL_WHEN` decides
    which ones *do* anything. `capability._POLICY_FIELDS` names `partialWhen`
    among the fields a site reads, which is enough for `rule-field-unread` --
    the field is read, and the condition names inside it were examined by
    nothing.

    So a condition added to the schema and written on a rule, with the predicate
    forgotten, passed every gate and never fired: the element kept the stronger
    verdict while the rule existed to say the mapping was lossy. Nothing could
    catch it in a test either, because an inert rule has no behaviour to pin --
    renaming the one condition that existed failed two tests, adding one that
    never existed failed none. It is decidable here instead, offline, from
    committed data.

    Both directions against the schema, because each is a different mistake.
    A key the schema allows and nothing implements is the inert rule waiting to
    be written, and catching it as the schema is edited is cheaper than catching
    it as the rule is. A condition implemented and not allowed is the opposite
    failure: the rule that would use it is rejected for naming something that
    works.
    """
    implemented = set(_plan.PARTIAL_WHEN_CONDITIONS)
    declared = set(
        ((rules_schema.get("$defs") or {}).get("partialWhen") or {}).get("properties") or {}
    )
    written = sum(
        len(rule.get("partialWhen") or {})
        for section in _SELECTED_SECTIONS for rule in rules.get(section) or []
    )
    out.cover(
        f"{len(implemented)} partialWhen conditions the planner implements: the same set "
        f"rules.schema.json allows, and each of the {written} a rule demotes on"
    )

    for section in _SELECTED_SECTIONS:
        for rule in rules.get(section) or []:
            for name in sorted(set(rule.get("partialWhen") or {}) - implemented):
                out.error(
                    "partial-when-implemented",
                    f"{section} {_rule_label(rule)}: demotes on {name!r}, which "
                    f"`plan._apply_partial_when` does not implement, so the condition never "
                    f"holds and the element keeps the stronger verdict this rule exists to "
                    f"take away. Implemented: {sorted(implemented)}.",
                )

    for name in sorted(declared - implemented):
        out.error(
            "partial-when-implemented",
            f"rules.schema.json allows partialWhen {name!r}, which "
            f"`plan._apply_partial_when` does not implement. A rule naming it would validate "
            f"and never fire. Give `plan._PARTIAL_WHEN` the predicate, or drop the key.",
        )
    for name in sorted(implemented - declared):
        out.error(
            "partial-when-declared",
            f"`plan._apply_partial_when` implements partialWhen {name!r}, which "
            f"rules.schema.json does not allow, so a rule naming a condition that works is "
            f"rejected for its shape. Add it to $defs.partialWhen.properties.",
        )


def _inventory_schema() -> dict[str, Any]:
    path = Path(__file__).resolve().parent.parent / "schemas" / "inventory.schema.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _rules_schema() -> dict[str, Any]:
    path = Path(__file__).resolve().parent.parent / "schemas" / "rules.schema.json"
    return json.loads(path.read_text(encoding="utf-8"))


def check_subjects_have_rules(rules: dict[str, Any], out: Compilation) -> None:
    """Every path a site selects on has at least one rule answering it.

    This is what keeps the decisions in the file. A path with no rule is a
    question the planner asks and the data does not answer -- which is how ten
    of them came to be written in `plan.py` while `ARCHITECTURE.md` described
    them as data. Declaring a site without writing its rule now fails the
    build, so the gap cannot be reopened quietly.

    The other direction is already covered: a rule no site selects is caught by
    `check_rules`.
    """
    subjects = {site.selects for site in dispatch.REGISTRY}
    answered = {
        rule.get("selects")
        for section in _SELECTED_SECTIONS
        for rule in rules.get(section) or []
    }
    out.cover(
        f"{len(subjects)} inventory paths the planner decides about: "
        f"each answered by at least one rule"
    )
    for subject in sorted(subjects - answered):
        site_names = [s.site for s in dispatch.REGISTRY if s.selects == subject]
        out.error(
            "subject-has-rule",
            f"{subject!r} is decided at {site_names} and no rule answers for it, so the "
            "decision is either hardcoded or absent. Write the rule.",
        )


def check_each_rule_has_one_site(rules: dict[str, Any], out: Compilation) -> None:
    """A rule belongs to exactly one site, or `reads` is asked of the wrong one.

    `governs` is a subset test, so a site declaring more keys than another
    governs that other's rules too: `plan._mcp` reads `(type, pattern)` and the
    agent rule pins only `type`, so without a vocabulary for `type` the MCP site
    claimed it. Nothing failed at runtime -- the criteria still picked the right
    rule -- but `rule-field-unread` then asked a site that never builds the item
    what fields it reads, which is the question that check exists to ask
    correctly.

    The fix is almost always a `values` entry: a site that says which literals
    it compares against stops governing rules about something else.
    """
    out.cover(
        f"{sum(len(rules.get(s) or []) for s in _SELECTED_SECTIONS)} rules: each governed by "
        f"exactly one site, so `reads` is asked of the site that builds the item"
    )
    for section in _SELECTED_SECTIONS:
        for rule in rules.get(section) or []:
            sites = [s for s in dispatch.REGISTRY if s.section == section and s.governs(rule)]
            if len(sites) > 1:
                out.error(
                    "rule-one-site",
                    f"{_rule_label(rule)}: governed by {sorted(s.site for s in sites)}. "
                    f"One of them reads more keys than the rule pins, so it claims a rule it "
                    f"never builds -- give it a `values` entry for the key that distinguishes them.",
                )


def check_apim_paths_are_apim(out: Compilation) -> None:
    """An `apim.*` path has to be APIM's objects the whole way down.

    `check_paths_are_fields` asks whether a path is declared in
    inventory.schema.json, and that is not the same question: the schema is a
    file we write, so widening it by hand makes the checker certify whatever was
    widened. That is exactly what happened to
    `apim.apis[].endpoints.surface` -- `endpoints` is a decomposition of this
    tool's and `surface` is a judgment about the *target*, and declaring them on
    `apim.apis[]` made both look like properties of an APIM API.

    The rule is narrower than "no derived data on an APIM object", because that
    would be too strict to be useful: `apim.apis[]` narrowed on `pattern` is
    honest and reads well. What a reading may not be is a *path segment*, since
    a path is the claim about whose object this is.
    """
    # What ARM returned, asked of the function that builds it rather than of a
    # list kept here. `_api_source` is the one place an APIM API's fields are
    # written down, so calling it is the narrowest true statement of them; a
    # list would be a second declaration, and the whole defect this check exists
    # for was a second declaration -- the schema -- being widened by hand until
    # it certified a path APIM has nothing to do with.
    from_arm = {
        "apim.apis[]": set(collect_mod._api_source({}, None))
        | {"workspace", "subscriptionRequired", "operations"},
        "apim.apis[].operations[]": {
            "name", "displayName", "method", "urlTemplate", "description", "policyId",
        },
        # The service is APIM's too, and was escaping this check only because its
        # paths do not begin with `apim.`. That is how
        # `service.networking.targetRequirement` survived: `networking` is
        # synthesised and `targetRequirement` is a judgment about the gateway.
        "service": set(collect_mod._service_source({})),
        "service.identity": {"type", "principalId", "tenantId", "userAssignedIdentities"},
    }
    readings = {
        path: set(keys) for path, keys in collect_mod.APIM_READINGS.items()
    }
    # The join this tool adds to every API: which asset it became, or why none.
    readings.setdefault("apim.apis[]", set()).update({"assetId", "excludedReason"})
    sites = [s for s in dispatch.REGISTRY
             if s.selects.startswith("apim.") or s.selects.split(".")[0] == "service"]
    out.cover(
        f"{len(sites)} sites naming an APIM object: each is APIM's the whole way down, "
        f"with this tool's readings only ever as `where` keys"
    )
    every_reading = {key for keys in readings.values() for key in keys}
    for site in sites:
        # Walk the path a segment at a time. Each one has to be a field the
        # object before it got from ARM.
        head, *rest = site.selects.split(".")
        prefix = head
        for segment in rest:
            known = from_arm.get(prefix + ("" if prefix.endswith("[]") else ""))
            bare = segment.replace("[]", "")
            if known is not None and bare not in known:
                why = ("is something this tool worked out" if bare in every_reading
                       else "is not a field APIM returns for that object")
                out.error(
                    "apim-path-is-apim",
                    f"{site.site}: selects {site.selects!r}, but {bare!r} {why}. A reading "
                    f"belongs in `where`, not in the path -- the path is the claim about whose "
                    f"object it is. APIM returns {sorted(known)}.",
                )
                break
            prefix = f"{prefix}.{segment}"
        allowed = readings.get(site.selects, set())
        for key in site.keys:
            if key in every_reading and key not in allowed:
                out.error(
                    "apim-path-is-apim",
                    f"{site.site}: narrows {site.selects!r} on {key!r}, which is a reading of a "
                    f"different object. Readings of this one: {sorted(allowed) or 'none declared'}.",
                )


def check_paths_are_fields(rules: dict[str, Any], inventory_schema: dict[str, Any],
                           out: Compilation) -> None:
    """What a rule selects, and every key it narrows with, has to exist.

    A rule used to name its subject with a label -- `publishedSurface` -- that
    appeared nowhere in the inventory, and the binding from a `where` key to
    the field it was compared against lived inside the resolver. So a rule
    could match on a field no record carries and simply never fire: the failure
    `rule-reachable` cannot see, because the key is one a site does read.

    A path is checkable, so both halves are checked here against the collector's
    own schema, the way `check_capabilities` checks a declared CLI option
    against the surface snapshot. Only `computed` keys are exempt, and they say
    so.
    """
    declared = _schema_paths(inventory_schema)
    checked = sum(1 + len([k for k in site.keys if k not in site.computed])
                  for site in dispatch.REGISTRY)
    out.cover(
        f"{checked} inventory paths across {len(dispatch.REGISTRY)} selection sites: "
        f"what each selects, and every field it narrows on, declared in inventory.schema.json"
    )
    for site in dispatch.REGISTRY:
        if not _path_declared(site.selects, declared):
            out.error(
                "inventory-path",
                f"{site.site}: selects {site.selects!r}, which inventory.schema.json does not "
                "declare. Either the path is wrong or the schema has drifted from the collector.",
            )
            continue
        for key in site.keys:
            if key in site.computed:
                continue
            path = f"{site.selects}.{key}"
            if _path_declared(path, declared):
                continue
            out.error(
                "inventory-path",
                f"{site.site}: {key!r} reads {path!r}, which inventory.schema.json does not "
                "declare. Either the path is wrong or the schema has drifted from the collector.",
            )


def _schema_paths(schema: dict[str, Any]) -> set[str]:
    """Every dotted property path the inventory schema declares."""
    defs = schema.get("$defs") or {}

    def walk(node: Any, seen: tuple[str, ...]) -> set[str]:
        found: set[str] = set()
        if not isinstance(node, dict):
            return found
        if "$ref" in node:
            name = node["$ref"].rsplit("/", 1)[-1]
            return set() if name in seen else walk(defs.get(name, {}), (*seen, name))
        for key, sub in (node.get("properties") or {}).items():
            found.add(key)
            found.update(f"{key}.{nested}" for nested in walk(sub, seen))
        if "items" in node:
            found |= walk(node["items"], seen)
        for combinator in ("oneOf", "anyOf", "allOf"):
            for sub in node.get(combinator) or []:
                found |= walk(sub, seen)
        return found

    return walk(schema, ())


def _path_declared(path: str, declared: set[str]) -> bool:
    """Whether the whole path exists, ignoring the `[]` that mark arrays.

    Whole, not its tail: `_schema_paths` resolves `$ref`s, so every shape is
    reachable by its full route from the root. Accepting a suffix would pass
    `assets.models[].endpoints.surface.status` on the strength of some other
    record having a `surface.status`, which is the drift this check exists to
    find rather than something to tolerate.
    """
    return path.replace("[]", "") in declared


def _check_combination(rules: dict[str, Any], out: Compilation) -> None:
    """What several rules may and may not say about one subject together.

    Two rules a site cannot tell apart used to be an error: selection was
    first-match, so the second was dead data. Now every applicable rule applies
    and `dispatch.combine` adds them up, so alikeness is ordinary. What is left
    to check is the part combining cannot do.

    `capabilityId` and `target` name the command that builds the object and the
    field it writes. A subject has one of each, so two rules naming different
    ones is a contradiction rather than a sum -- combining would silently take
    the first and the other would never be built.

    A `proposal` has to be one of the `options` the combination offers, or the
    item proposes an answer it will not accept. That could hold rule by rule
    before and stop holding once two rules merge, which is exactly the kind of
    thing only the combined view sees.
    """
    counted = sum(len(rules.get(section) or []) for section in _SELECTED_SECTIONS)
    out.cover(
        f"{counted} rules combined pairwise per site: no two name different "
        f"capabilities or targets for one subject, and every proposal survives the union"
    )
    for section in _SELECTED_SECTIONS:
        for site in [s for s in dispatch.REGISTRY if s.section == section]:
            governed = [r for r in rules.get(section) or [] if site.governs(r)]
            for first, second in itertools.combinations(governed, 2):
                if not _can_co_apply(first, second):
                    continue
                for field in ("capabilityId", "target"):
                    one, other = first.get(field), second.get(field)
                    if one and other and one != other:
                        out.error(
                            "rule-combination",
                            f"{section}: {_rule_name(first)} and {_rule_name(second)} can both "
                            f"apply to one subject at {site.site} and name different {field} "
                            f"values ({one!r}, {other!r}). A subject has one; combining would "
                            "take the first and never build the other.",
                        )
                combined = dispatch.combine([first, second])
                offered = {
                    option["value"] if isinstance(option, dict) else option
                    for option in combined.get("options") or []
                }
                proposal = combined.get("proposal")
                if proposal and offered and proposal not in offered:
                    out.error(
                        "rule-combination",
                        f"{section}: {_rule_name(first)} and {_rule_name(second)} combine to "
                        f"propose {proposal!r}, which is not among the options they offer "
                        f"({sorted(offered)}).",
                    )


def _can_co_apply(first: dict[str, Any], second: dict[str, Any]) -> bool:
    """Whether some subject could match both rules.

    Conservative where it has to be: two rules can co-apply unless something
    they both pin makes them exclusive. `{"catalogueFetched": true}` and
    `{"catalogueFetched": false}` never meet.

    `name` and `family` are the exception, and not pinning the same key is not
    enough to tell. An element's family is a function of its name, so a rule
    naming `ip-filter` and one naming family `transform` cannot both apply --
    and read as though they could, every by-name policy rule pairs with every
    family rule and the check drowns in its own noise.
    """
    if bool(first.get("fallback")) != bool(second.get("fallback")):
        return False
    one, other = first.get("where") or {}, second.get("where") or {}
    for key in set(one) & set(other):
        if not _predicates_can_agree(one[key], other[key]):
            return False
    for named, familied in ((one, other), (other, one)):
        names, family = named.get("name"), familied.get("family")
        if names and family and not any(family_of(name) == family for name in names):
            return False
    return True


def _predicates_can_agree(first: Any, second: Any) -> bool:
    """Whether one value could satisfy both predicates on the same key."""
    if isinstance(first, dict) or isinstance(second, dict):
        if isinstance(first, dict) and isinstance(second, dict):
            return first.get("nonEmpty") == second.get("nonEmpty")
        return True
    return bool(set(dispatch.literals(first)) & set(dispatch.literals(second)))


def _rule_name(rule: dict[str, Any]) -> str:
    return rule.get("id") or _rule_label(rule)


# What a `where` value may be, and nothing else. Three forms cover all of
# today's rules with nothing left over; a fourth would start `where` down the
# road to a query language, and the checker is where that road is closed.
def _is_predicate(value: Any) -> bool:
    if isinstance(value, dict):
        return set(value) == {"nonEmpty"} and isinstance(value["nonEmpty"], bool)
    if isinstance(value, list):
        return bool(value) and all(isinstance(alt, (str, bool, int, float)) for alt in value)
    return value is None or isinstance(value, (str, bool, int, float))


def check_where_operators(rules: dict[str, Any], out: Compilation) -> None:
    """Every predicate is equals, one of, or non-empty.

    `derived` was a second block of predicates beside `where`, and checked
    against what each one computed, not one of the five was a different kind of
    question: `policiesBypassed: true` tested `policiesApplied is False` -- an
    equality on a real field, misfiled, and inverted in the name so a reader had
    to negate it; the other four were a non-empty test on a field the collector
    writes. Folding them into `where` is only an improvement while `where` stays
    three forms wide, so this is what holds it there.
    """
    counted = sum(
        len(rule.get("where") or {})
        for section in _SELECTED_SECTIONS for rule in rules.get(section) or []
    )
    out.cover(f"{counted} where predicates: each equals, one of, or non-empty")
    for section in _SELECTED_SECTIONS:
        for rule in rules.get(section) or []:
            for key, predicate in (rule.get("where") or {}).items():
                if _is_predicate(predicate):
                    continue
                out.error(
                    "where-operator",
                    f"{section} {_rule_label(rule)}: {key!r} is {predicate!r}, which is none of "
                    "the three forms `where` takes: a value for equals, an array for one of, "
                    '{"nonEmpty": bool} for non-empty or empty. A predicate needing more than '
                    "those belongs in code.",
                )


def _check_required_fields(rules: dict[str, Any], out: Compilation) -> None:
    """`verdict` decides an item's status, and assets read it with a bare subscript.

    Structural rules used to be exempt, because `plan._structural` hardcoded a
    verdict per branch and never consulted the rule. It consults it now, so the
    exemption is gone and all three sections are held to the same thing.
    """
    for section in _SELECTED_SECTIONS:
        for rule in rules.get(section) or []:
            if "verdict" not in rule:
                out.error(
                    "rule-has-verdict",
                    f"{section} {_rule_label(rule)}: has no verdict, which decides the item's status",
                )


# ------------------------------------------------------------- the shapes

SCHEMAS_DIR = Path(__file__).resolve().parent.parent / "schemas"

# Enough to show the shape of the problem without burying the other checks.
_SCHEMA_ERROR_LIMIT = 25


def check_schemas(catalog: dict[str, Any], rules: dict[str, Any], out: Compilation) -> None:
    """Both data files against their JSON Schema.

    They had none until now, which is how a rule came to match on a key that
    existed nowhere else in the tree. Both schemas close `additionalProperties`,
    so an invented key is rejected at the shape level before anything has to
    reason about whether it could ever be selected.

    Without `jsonschema` installed this degrades to a notice rather than
    passing quietly: a check that cannot run has not succeeded.
    """
    out.cover("catalog and rules against their schemas, unknown keys rejected")
    try:
        import jsonschema  # type: ignore
    except ImportError:
        out.warn(
            "schema",
            "jsonschema is not installed, so the catalog and rules were not shape-checked. "
            "Install the 'validate' or 'dev' extra.",
        )
        return

    for document, schema_name, label in (
        (catalog, "capabilities.schema.json", "catalog"),
        (rules, "rules.schema.json", "rules"),
    ):
        try:
            schema = json.loads((SCHEMAS_DIR / schema_name).read_text(encoding="utf-8"))
        except OSError as exc:
            out.error("schema", f"{schema_name} is unavailable: {exc}")
            continue
        validator = jsonschema.Draft202012Validator(schema)
        errors = sorted(validator.iter_errors(document), key=lambda e: list(e.path))
        for error in errors[:_SCHEMA_ERROR_LIMIT]:
            where = "/".join(str(part) for part in error.path) or "<root>"
            out.error("schema", f"{label} {where}: {error.message}")
        if len(errors) > _SCHEMA_ERROR_LIMIT:
            # Said rather than left implicit: a reader who fixes every line
            # printed here and expects a clean run should know there is more.
            out.error(
                "schema",
                f"{label}: and {len(errors) - _SCHEMA_ERROR_LIMIT} further schema "
                f"error(s), not shown",
            )


# ------------------------------------------------------------------ entry

def find_surface(catalog: dict[str, Any], directory: Path | None = None) -> Path:
    """The snapshot for the release a catalog documents."""
    directory = directory or CAPABILITIES_DIR
    version = (catalog.get("cliEvidence") or {}).get("documentedVersion")
    return directory / f"cli-surface-{version}.json"


def compile_contract(
    catalog_path: Path,
    rules_path: Path,
    surface_path: Path,
    *,
    newest_release: str | None = None,
) -> Compilation:
    out = Compilation()
    try:
        catalog = json.loads(catalog_path.read_text(encoding="utf-8-sig"))
        rules = json.loads(rules_path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        out.error("load", f"capability data unavailable: {exc}")
        return out
    except json.JSONDecodeError as exc:
        out.error("load", f"capability data is not valid JSON: {exc}")
        return out

    try:
        surface = json.loads(surface_path.read_text(encoding="utf-8-sig"))
    except OSError:
        out.error(
            "load",
            f"no CLI surface snapshot at {surface_path}. Generate one with "
            f"scripts/azcli_aigw_export.py against the pinned wheel.",
        )
        return out
    except json.JSONDecodeError as exc:
        out.error("load", f"the CLI surface snapshot is not valid JSON: {exc}")
        return out

    check_schemas(catalog, rules, out)
    check_capabilities(catalog, surface, out)
    check_service_only(catalog, out)
    check_pins(catalog, catalog_path, rules, surface, out)
    check_rules(catalog, rules, out)
    check_where_operators(rules, out)
    check_policy_vocabulary(rules, out)
    check_partial_when_conditions(rules, _rules_schema(), out)
    check_fragment_dispositions(rules, out)
    check_subjects_have_rules(rules, out)
    check_paths_are_fields(rules, _inventory_schema(), out)
    check_apim_paths_are_apim(out)
    check_each_rule_has_one_site(rules, out)
    if newest_release:
        check_release_pin(catalog, newest_release, out)
    return out
