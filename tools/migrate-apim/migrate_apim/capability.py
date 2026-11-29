"""What the target can actually do, and how APIM shapes land on it.

Two data files, loaded together:

* ``capabilities/aigateway-<cli>.json`` — a curated table of `az aigateway`
  operations pinned to a CLI revision. Declares what *should* exist.
* ``capabilities/rules.json`` — source shape to target capability, with the
  verdict and the plan-item kind to raise when the mapping is not direct.

The declared table is paired with a runtime probe of the installed extension, so
a capability the docs promise but the installed CLI does not expose is reported
``unavailable`` rather than silently planned against. The probe is injectable:
tests pass their own, and never shell out.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from . import dispatch
from .azcli import az_argv
from .dispatch import selector

# Everything a policy rule may narrow on, declared once. There used to be four
# sites here -- an element-name pass, a family pass, an expression pass and a
# terminal one -- tried in order, with the first to answer winning and every
# later rule discarded. That ordering lived in code and nothing in the data
# showed it, so a family rule could state something false about one of its
# members and compile clean because a name rule shadowed it.
#
# Now every applicable rule applies and `dispatch.combine` adds them up.
_POLICY_FIELDS = (
    "verdict", "answer", "capabilityId", "target", "proposal", "rationale",
    "options", "partial", "partialWhen", "batchOn",
    # A rule that hands its subject to another object names what carries it,
    # and what to say when nothing does. Read in `plan._policies`, which checks
    # the promise rather than taking it: an element excluded on the strength of
    # an item that was never raised leaves no trace at all.
    "carriedBy", "uncarried",
)
POLICY_RULE = selector(
    "policies", selects="apim.policies[].elements[]",
    keys=("name", "family", "expressionIds", "credentialParameter", "underConditional"),
    # Whether a branch decides if this element runs is a property of how the
    # element was reached, not of the element: a fragment included inside a
    # `choose` runs conditionally however unconditionally its own body reads.
    # The planner works it out from the policy graph, so there is no field for
    # the path check to find.
    computed=("underConditional",),
    site="capability.policy_rules", reads=_POLICY_FIELDS,
)
# What answers when nothing else does. The one ordering-dependent construct
# left, and it is a default rather than a search: a fallback applies only to a
# subject no ordinary rule matched. Two rules are fallbacks -- the terminal one,
# which makes an unmapped element impossible rather than merely unlikely, and
# the expression rule, whose own note said it was "reached only by an element
# with no rule of its own and no family rule. The ordering is in the code, not
# in a priority here." Flagging it moves that ordering out of the code and into
# the data, where it can be read.
POLICY_FALLBACK = selector(
    "policies", selects="apim.policies[].elements[]", fallback=True,
    keys=("expressionIds",),
    site="capability.policy_rules fallback", reads=_POLICY_FIELDS,
)


def resolve_policy_rules(
    rules: list[dict[str, Any]], element_name: str, *, family: str = "",
    has_expression: bool = False, credential_parameter: str | None = None,
    under_conditional: bool = False,
) -> list[dict[str, Any]]:
    """Every rule that applies to one policy element, in file order.

    A module-level function because `compile` has to ask the same question of a
    raw rules document, and asking it a second way is how the two answers drift.

    `has_expression` is `bool(element["expressionIds"])`, which is all the
    `nonEmpty` form asks, so the bool stands in for the list.
    """
    criteria = {
        "name": element_name,
        "family": family,
        "expressionIds": has_expression,
        "credentialParameter": credential_parameter,
        "underConditional": under_conditional,
    }
    matched = POLICY_RULE.all(rules, **criteria)
    return matched or POLICY_FALLBACK.all(rules, **criteria)

CAPABILITIES_DIR = Path(__file__).resolve().parent.parent / "capabilities"
# Discovered rather than written down. The catalog is renamed on every CLI
# release it adopts, and a constant left behind does not degrade `plan`, it
# stops it. Writing the version here would also put a Python edit in the middle
# of a data change, which is the one step of adopting a release that nothing
# would check. the export job resolves it the same way, and
# `test_capability.py` pins that exactly one catalog is present.
_CATALOGS = sorted(path.name for path in CAPABILITIES_DIR.glob("aigateway-*.json"))
DEFAULT_CATALOG = _CATALOGS[0] if len(_CATALOGS) == 1 else ""

# A probe maps an `az aigateway` command path to the option names the installed
# extension exposes for it, or None when the command is absent.
Probe = Callable[[list[str]], "set[str] | None"]

# Whether the `az aigateway` extension is installed at all. A per-command probe
# cannot tell "this command is missing" from "nothing is installed"; this can.
Presence = Callable[[], bool]


class CapabilityError(RuntimeError):
    pass


@dataclass
class Capability:
    id: str
    command: list[str]
    read: list[str]
    kind: str
    options: list[str]
    required: list[str]
    approval_class: str
    limitations: list[str]
    support: str = "declared"  # declared | conditional | unavailable
    missing_options: list[str] = field(default_factory=list)

    @property
    def usable(self) -> bool:
        return self.support in {"declared", "conditional"}

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "command": self.command,
            "read": self.read,
            "kind": self.kind,
            "required": self.required,
            "approvalClass": self.approval_class,
            "limitations": self.limitations,
            "support": self.support,
            "missingOptions": self.missing_options,
        }


class CapabilityMap:
    """The target's capability table plus the APIM mapping rules."""

    def __init__(
        self,
        catalog: dict[str, Any],
        rules: dict[str, Any],
        *,
        catalog_name: str | None = None,
    ) -> None:
        self.catalog = catalog
        self.rules = rules
        # The catalog actually loaded, so a plan built with --capabilities
        # records the table it was planned against rather than the default.
        self.catalog_name = catalog_name or Path(DEFAULT_CATALOG).stem
        self.capabilities: dict[str, Capability] = {}
        for raw in catalog.get("capabilities", []):
            self.capabilities[raw["id"]] = Capability(
                id=raw["id"],
                command=list(raw.get("command") or []),
                read=list(raw.get("read") or []),
                kind=raw.get("kind") or "",
                options=list(raw.get("options") or []),
                required=list(raw.get("required") or []),
                approval_class=raw.get("approvalClass") or "consequential",
                limitations=list(raw.get("limitations") or []),
            )
        self.unsupported: list[str] = list(catalog.get("unsupported") or [])
        # Capabilities the gateway has that this CLI cannot author. Apart from
        # `unsupported` on purpose: one means the workload cannot move, the
        # other that it moves by hand.
        self.service_only: list[dict[str, Any]] = [
            entry for entry in (catalog.get("serviceOnly") or []) if isinstance(entry, dict)
        ]
        self.probed = False
        # What `az aigateway` is actually installed, filled in by a probe.
        # `cliVersion` is the catalog's documented version and says nothing
        # about this machine, so a plan reporting only that read as a claim
        # about the install -- "against CLI 1.0.0b31" beside a b26 extension.
        self.installed_version: str | None = None

    # ------------------------------------------------------------- loading

    @classmethod
    def load(
        cls,
        *,
        catalog_path: Path | None = None,
        rules_path: Path | None = None,
    ) -> "CapabilityMap":
        catalog_path = catalog_path or CAPABILITIES_DIR / DEFAULT_CATALOG
        rules_path = rules_path or CAPABILITIES_DIR / "rules.json"
        try:
            catalog = json.loads(catalog_path.read_text(encoding="utf-8-sig"))
            rules = json.loads(rules_path.read_text(encoding="utf-8-sig"))
        except OSError as exc:
            raise CapabilityError(f"capability data unavailable: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise CapabilityError(f"capability data is not valid JSON: {exc}") from exc
        return cls(catalog, rules, catalog_name=catalog_path.stem)

    @property
    def cli_version(self) -> str | None:
        return (self.catalog.get("cliEvidence") or {}).get("documentedVersion")

    # -------------------------------------------------------------- probe

    def probe(self, probe: Probe | None = None, *, available: Presence | None = None
              ) -> "CapabilityMap":
        """Reconcile the declared table against the installed extension.

        A command the catalog declares but the CLI does not expose becomes
        ``unavailable``; one exposed without a required option is also
        ``unavailable``, naming the option. Without a probe the table stays
        ``declared`` and nothing is claimed about the local install.

        A probe can only speak for an extension that is *there*. When
        ``az aigateway`` is absent altogether, every command reads as missing,
        which would demote the whole catalog to ``unavailable`` and turn native
        mappings into blocking losses. That is an unknown, not an absence, so it
        raises instead. Supplying ``probe`` yourself asserts the presence
        question is already answered; pass ``available`` to override either way.
        """
        if available is None:
            available = (lambda: True) if probe is not None else az_extension_present
        if not available():
            raise CapabilityError(
                "the 'aigateway' az extension is not installed, so the installed CLI cannot be "
                "probed. Install it, or plan without --probe-cli to use the declared table."
            )
        probe = probe or az_option_probe
        for capability in self.capabilities.values():
            options = probe(capability.command)
            if options is None:
                capability.support = "unavailable"
                capability.missing_options = []
                continue
            missing = [name for name in capability.required if name not in options]
            capability.missing_options = missing
            capability.support = "unavailable" if missing else "conditional"
        self.probed = True
        if self.installed_version is None:
            self.installed_version = az_extension_version()
        return self

    # --------------------------------------------------------------- rules

    def capability(self, capability_id: str | None) -> Capability | None:
        return self.capabilities.get(capability_id) if capability_id else None

    def asset_rules(self) -> list[dict[str, Any]]:
        return list(self.rules.get("assets") or [])

    def structural_rules(self) -> list[dict[str, Any]]:
        return list(self.rules.get("structural") or [])

    def policy_rules(self, element_name: str, *, family: str = "",
                     has_expression: bool = False,
                     credential_parameter: str | None = None,
                     under_conditional: bool = False) -> list[dict[str, Any]]:
        """Every rule that applies to one policy element.

        More than one is ordinary and is the point: a rule saying the element
        maps and another saying some property of it does not are both true, and
        `dispatch.combine` is what says what they amount to together.

        ``credential_parameter`` and ``under_conditional`` are the two things a
        rule may narrow on that are not plain fields of the element -- the first
        is written by the collector only for a parameter setter carrying the
        upstream credential, the second is worked out from the policy graph.
        Left unsupplied they read as absent.
        """
        return resolve_policy_rules(
            self.rules.get("policies") or [], element_name,
            family=family, has_expression=has_expression,
            credential_parameter=credential_parameter,
            under_conditional=under_conditional,
        )

    def policy_decision(self, element_name: str, **criteria: Any) -> dict[str, Any]:
        """What every applicable rule decides about one policy element."""
        return dispatch.combine(self.policy_rules(element_name, **criteria))

    def terminal_policy_rule(self) -> dict[str, Any] | None:
        """The rule that answers for an element nothing else recognises.

        Named apart from the rest because reaching it is not the same as being
        mapped: `compile` holds every element the tool knows of to a rule of its
        own, so arriving here means the vocabulary has grown. It is the last
        fallback in the file, which is the one that pins no predicate at all.
        """
        return next(
            (rule for rule in self.rules.get("policies") or []
             if POLICY_FALLBACK.governs(rule) and not (rule.get("where") or {})),
            None,
        )

    def service_only_entry(self, entry_id: str) -> dict[str, Any] | None:
        """A capability the gateway has and the CLI cannot author."""
        for entry in self.service_only:
            if entry.get("id") == entry_id:
                return entry
        return None

    def publishable_routes(self) -> list[str]:
        return list(self.rules.get("publishableRoutes") or [])

    def to_dict(self) -> dict[str, Any]:
        return {
            "catalog": self.catalog_name,
            # The version the catalog documents. It is a fact about this file,
            # not about the machine, which is why the installed one is reported
            # beside it rather than folded into it.
            "cliVersion": self.cli_version,
            "installedVersion": self.installed_version,
            "probed": self.probed,
            "capabilities": {cid: cap.support for cid, cap in sorted(self.capabilities.items())},
            "unsupported": self.unsupported,
            "serviceOnly": [entry.get("id") for entry in self.service_only],
        }


# ---------------------------------------------------------------- probing


def az_extension_present(*, timeout: int = 30) -> bool:
    """Whether `az aigateway` resolves at all.

    Asks the one question the per-command probe cannot: an uninstalled extension
    makes every command look absent, which is an unknown about the local CLI
    rather than evidence the target lacks the capability.
    """
    try:
        proc = subprocess.run(
            az_argv(["az", "aigateway", "--help"]), capture_output=True, text=True, timeout=timeout
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):  # pragma: no cover
        return False
    return proc.returncode == 0


def az_extension_version(*, timeout: int = 30) -> str | None:
    """The installed `aigateway` extension's version, or None if unreadable.

    Reported beside the catalog's documented version rather than in place of
    it: the two answer different questions, and a plan that printed only the
    documented one read as a statement about the machine it was built on.
    """
    try:
        proc = subprocess.run(
            az_argv(["az", "extension", "show", "-n", "aigateway", "--query", "version", "-o", "tsv"]),
            capture_output=True, text=True, timeout=timeout,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):  # pragma: no cover
        return None
    if proc.returncode != 0:  # pragma: no cover
        return None
    return proc.stdout.strip() or None


def az_option_probe(command: Iterable[str], *, timeout: int = 30) -> set[str] | None:
    """Ask the installed extension which options a command exposes.

    Returns None when the command is not exposed. Raises when the probe itself
    could not run: with the extension already established as present, a timeout
    says nothing about the command, and reporting it as absent would turn a
    native mapping into a blocking loss on the strength of a slow subprocess.
    """
    argv = ["az", "aigateway", *command, "--help"]
    try:
        proc = subprocess.run(az_argv(argv), capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:  # pragma: no cover
        raise CapabilityError(f"the az CLI could not be run to probe {' '.join(argv)}") from exc
    except subprocess.TimeoutExpired as exc:  # pragma: no cover
        raise CapabilityError(
            f"probing `{' '.join(argv)}` timed out after {timeout}s, so whether the installed CLI "
            "exposes it is unknown. Re-run, or plan without --probe-cli to use the declared table."
        ) from exc
    if proc.returncode != 0:
        return None
    options: set[str] = set()
    for line in proc.stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("--"):
            for token in stripped.split():
                if token.startswith("--"):
                    options.add(token.lstrip("-").rstrip(":,"))
    return options
