"""Execute a settled plan against the target gateway, one phase at a time.

Migration is additive. Every operation here provisions into the gateway; nothing
is ever written to the source APIM, so a half-finished run leaves a partially
built gateway and a source still serving exactly as before. Retiring anything
from APIM is the operator's decision after validating the new gateway.

Three properties make a partial run recoverable without a transaction:

* **Read before write.** Every step reads its target first and skips the write
  when the desired state is already there, which is both how a re-run resumes
  and how an ambiguous failure recovers. An object that is there and *different*
  is reported rather than overwritten, where the write is a create.
* **The journal is the history.** The plan stays intent; what happened lives
  beside it, so a failed run resumes instead of restarting.
* **Ambiguity is named.** A write whose outcome could not be established is
  ``mutationUnknown`` and is never blindly retried -- the next run reconciles it
  by reading the target.
"""

from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import json
import os
import re
import subprocess
import tempfile
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import arm as arm_mod
from . import ids, secretrefs
from .azcli import CLI_MISSING, az_argv, az_executable
# The marker the planner writes where a tool server's OpenAPI contract goes,
# imported rather than respelled. A `$`-prefixed key is this tool's notation
# for "resolved on the way out" and every one of them must have a resolver;
# `$fromExport` had none for several releases, and a marker and its resolver
# spelled in two places is how that stayed invisible.
from .plan import (
    KEY_ACCESS_PREREQUISITE, OPENAPI_MARKER, TRANSLATE_TO_CEL, alias_condition,
    is_master_subscription, routing_aliases, routing_backend_key, routing_conditions,
)
from .resolve import ResolveError, resolve_secret

SCHEMA_VERSION = "1.0"

KEY_ACCESS_REQUIREMENT = (
    "Stop before executing keys: a gateway Owner must confirm key-based access is "
    "enabled with the required risk acknowledgment and Azure Policy compliance. "
    f"Re-plan if {KEY_ACCESS_PREREQUISITE} is absent, then acknowledge it only "
    "after Owner confirmation. Without it, the entire keys phase refuses execution "
    "before any step. Acknowledgement is not a live check. This tool cannot detect "
    "disableLocalAuth with the current API definition and pinned CLI. If access is "
    "disabled or cannot be established, choose entra-rbac and re-plan; do not skip phases."
)

# What a rehearsal puts where the contract would go. Distinct from the
# credential placeholder beside it so a reviewer reading a dry run's payload
# can see which of the two was left unresolved and why.
EXPORTED_AT_APPLY_TIME = "<exported at apply time>"

# Dependency order. MCP and telemetry do not depend on the model chain, but the
# phases still run in sequence so an operator always knows where they are.
PHASES: tuple[str, ...] = (
    "gateway", "identity", "providers", "models", "aliases", "toolServers", "policies", "keys",
)

PHASE_FOR_CAPABILITY = {
    "gateway.create": "gateway",
    "identity.assign": "identity",
    "provider.create": "providers",
    "model.create": "models",
    "alias.create": "aliases",
    "mcp.create": "toolServers",
    "policy.update": "policies",
    "model.policy": "policies",
    "key.create": "keys",
    "telemetry.create": "keys",
}

# Step outcomes that stop a phase rather than letting the next step build on
# them. `conflict` is one of these: the object in the target is not the one the
# plan asks for, and every later phase assumes it is -- models register under a
# provider, aliases point at models. Named once because three places ask the
# question, and a status half of them recognised would stop a phase here and
# still read as `pending` on the checklist.
STUCK: frozenset[str] = frozenset({"failed", "mutationUnknown", "conflict"})

# Injected so tests never shell out.
Runner = Callable[[list[str], dict[str, Any] | None], "CommandResult"]


class ApplyError(RuntimeError):
    pass


@dataclass
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def json(self) -> Any:
        try:
            return json.loads(self.stdout)
        except (json.JSONDecodeError, TypeError):
            return None


@dataclass
class Target:
    subscription: str
    resource_group: str
    name: str

    @classmethod
    def parse(cls, resource_id: str) -> "Target":
        parts = (resource_id or "").strip("/").split("/")
        lowered = [p.lower() for p in parts]
        try:
            return cls(
                subscription=parts[lowered.index("subscriptions") + 1],
                resource_group=parts[lowered.index("resourcegroups") + 1],
                name=parts[lowered.index("aigateways") + 1],
            )
        except (ValueError, IndexError) as exc:
            raise ApplyError(
                f"the plan's target is not a Microsoft.ApiManagement/aigateways resource id: {resource_id!r}"
            ) from exc

    @property
    def selectors(self) -> list[str]:
        return ["--subscription", self.subscription, "-g", self.resource_group]


@dataclass
class Step:
    item_id: str
    capability_id: str
    phase: str
    objects: list[dict[str, Any]] = field(default_factory=list)
    status: str = "pending"
    detail: str = ""
    argv: list[str] = field(default_factory=list)
    # Every command the step would run, not just the first. A rehearsal is the
    # gate an operator approves a phase from, and one item routinely covers
    # many objects -- seven aliases under a single naming decision. Showing one
    # command asked them to approve six they never saw.
    commands: list[list[str]] = field(default_factory=list)
    # What the `@file` arguments of `commands[i]` stand for, redacted for
    # display. A builder that writes its payload to a temporary file leaves the
    # command saying `@<tempfile>`, and the fields the step is being approved
    # for -- an endpoint, a resource id, an authentication mode -- are all in
    # that file. Held beside the command and kept out of `to_dict`: the journal
    # records what ran, and a payload on disk is one more place a credential
    # could end up, where printing it is bounded by the run that prints it.
    payloads: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "itemId": self.item_id,
            "capabilityId": self.capability_id,
            "phase": self.phase,
            "status": self.status,
            "detail": self.detail,
            "argv": self.argv,
            "commands": self.commands,
        }

    def rehearsal(self) -> list[tuple[list[str], dict[str, Any]]]:
        """Every command this step would run, each with what its `@file` carries.

        Paired here rather than by the caller, because the two lists are only
        parallel by construction: a command built before this field existed, or
        read back off a journal, has no payload and must still print.
        """
        commands = self.commands or ([self.argv] if self.argv else [])
        return [
            (argv, self.payloads[index] if index < len(self.payloads) else {})
            for index, argv in enumerate(commands)
        ]


# ------------------------------------------------------------------ preflight

# What a live read established about a prerequisite, as opposed to what somebody
# said about it. Kept apart from acknowledgement everywhere the two are shown
# together: collapsing them would let a claim read as a check, and the case this
# exists for is the one where they disagree.
SATISFIED = "satisfied"
UNSATISFIED = "unsatisfied"


def preflight(plan: dict[str, Any], inventory: dict[str, Any], *, runner: Runner | None = None,
              journal: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Everything checkable before the first write.

    There is no transaction across steps, so the cost of discovering a problem
    halfway is a gateway that is half built. Each finding is blocking or not;
    `apply` refuses while any blocking one stands.

    `journal` carries what has been acknowledged. Without it the prerequisite
    note is the same list every time, which is what an operator working through
    them one at a time saw: three acknowledgements, three identical preflights,
    and no way to tell from the output that any of them had registered.
    """
    findings: list[dict[str, Any]] = []

    def finding(code: str, blocking: bool, message: str, remedy: str = "") -> None:
        findings.append({"code": code, "blocking": blocking, "message": message, "remedy": remedy})

    target_id = (plan.get("target") or {}).get("resourceId")
    if not target_id:
        finding("noTarget", True, "The plan does not say where it deploys to.",
                "Re-run plan with --target <gateway resource id>.")
    else:
        try:
            Target.parse(target_id)
        except ApplyError as exc:
            finding("badTarget", True, str(exc))

    # The capability table is the catalog's declaration unless somebody asked
    # for a probe, and nothing ever mentioned that it could be asked for:
    # `--probe-cli` is opt-in, apply never probes, and SKILL.md does not name
    # it. So a command the installed extension does not expose is discovered
    # when its step fails, which is the one moment preflight exists to avoid.
    caps = (plan.get("target") or {}).get("capabilities") or {}
    if caps and not caps.get("probed"):
        finding(
            "capabilitiesNotProbed", False,
            f"The plan was built against catalog {caps.get('cliVersion')} as declared; the "
            "installed `az aigateway` was not asked what it exposes. A command this catalog "
            "declares and your extension lacks will fail when its step runs.",
            "Re-run plan with --probe-cli to reconcile the two before writing anything.",
        )

    unsettled = [i for i in plan.get("items") or [] if i.get("status") in {"needs-decision", "stale"}]
    if unsettled:
        finding(
            "unsettled", True,
            f"{len(unsettled)} item(s) still need a decision: "
            + ", ".join(i["id"] for i in unsettled[:5]) + ("..." if len(unsettled) > 5 else ""),
            "Adapt them, then re-run plan.",
        )

    # Work the plan knows it cannot carry out. Stopping here rather than at the
    # phase that hits it means the operator finds out while the plan can still
    # be fixed, instead of part-way through a migration that cannot finish.
    gaps = plan.get("plannerGaps") or []
    if gaps:
        finding(
            "plannerGap", True,
            f"{len(gaps)} item(s) describe work the plan cannot produce: "
            + "; ".join(f"{g['id']}: {g['gap']}" for g in gaps[:3])
            + ("..." if len(gaps) > 3 else ""),
            "Re-collect the inventory and re-run plan, or settle the items named above.",
        )

    orphans = plan.get("orphanedDecisions") or []
    if orphans:
        finding(
            "orphanedDecisions", True,
            f"{len(orphans)} settled decision(s) no longer attach to an item.",
            "Re-apply them to the items that replaced them, or confirm they are not needed.",
        )

    alias_steps = [step for step in steps_for(plan) if step.capability_id == "alias.create"]
    conditional = False
    for step in alias_steps:
        for alias in step.objects:
            for backend in alias.get("backendModels") or []:
                if backend.get("when") is None:
                    continue
                conditional = True
                try:
                    alias_condition(backend["when"])
                except ValueError as exc:
                    finding("invalidAliasCondition", True, f"{step.item_id}: {exc}", "Re-run plan.")
    items = plan.get("items") or []
    aliases = routing_aliases(items)
    for item in items:
        decision = item.get("decision")
        value = decision.get("value") if isinstance(decision, dict) else decision
        if item.get("status") != "adapted" or value != TRANSLATE_TO_CEL:
            continue
        evidence = (item.get("evidence") or {}).get("celRouting") or {}
        targets = aliases.get(evidence.get("assetId"), [])
        try:
            conditions = routing_conditions(decision, evidence, targets)
            if any(conditions[routing_backend_key(alias, backend)] != backend.get("when")
                   for alias in targets for backend in alias["backendModels"]):
                raise ValueError("planned alias conditions do not match the settled proposal")
        except ValueError as exc:
            finding("invalidCelRouting", True, f"{item['id']}: {exc}",
                    "Correct the proposal and re-run plan.")
    if conditional and runner and not any(f["blocking"] for f in findings):
        installed = runner(
            ["az", "extension", "show", "-n", "aigateway", "--query", "version", "-o", "tsv"], None,
        )
        version = installed.stdout.strip() if installed.ok else ""
        if not _cli_can_write_alias_conditions(version):
            finding("aliasConditionCli", True,
                    f"Installed CLI support for alias conditions is unavailable ({version or 'version unreadable'}).",
                    "Install an aigateway extension that supports backend-model conditions.")

    if any(_is_master_key(obj)
           for step in steps_for(plan) if step.capability_id == "key.create"
           for obj in step.objects):
        finding(
            "masterKey", True,
            "The plan would recreate APIM's built-in master subscription as a gateway API key.",
            "Re-run plan to remove master key targets. Supply caller object IDs and "
            "least-privilege asset scopes through prereq:caller-rbac; do not enable key-based "
            "access or skip a configuration phase to work around this.",
        )

    if _has_key_create_steps(steps_for(plan)):
        finding(
            "keyAccessUnverified", False,
            "This plan opts into runtime keys. The current API definition and pinned CLI do not "
            "expose disableLocalAuth, so this tool cannot detect whether key-based access is "
            "enabled. Key metadata read-back does not establish that state.",
            KEY_ACCESS_REQUIREMENT,
        )

    # A secret that cannot be retrieved mechanically stops a step mid-phase.
    secrets_by_id = {entry["id"]: entry for entry in inventory.get("secrets") or []}
    needed = _needed_secret_refs(plan)
    unretrievable = [
        ref for ref in needed
        if ref in secrets_by_id and not secrets_by_id[ref].get("retrievable")
    ]
    missing = [ref for ref in needed if ref not in secrets_by_id]
    if unretrievable:
        finding("secretNotRetrievable", True,
                f"{len(unretrievable)} credential(s) cannot be retrieved automatically: "
                + ", ".join(unretrievable[:3]),
                "Re-provision them on the target, or supply them another way.")
    if missing:
        finding("secretMissing", True,
                f"{len(missing)} referenced credential(s) are not in the inventory: "
                + ", ".join(missing[:3]),
                "Re-collect the inventory.")
    # `retrievable` says a documented retrieval recipe exists for that class of
    # credential, not that this run's identity can execute it. Nothing has
    # fetched anything yet, so a silent pass here would present an untried
    # recipe as a settled one -- and the first attempt happens mid-phase, which
    # is the cost preflight exists to avoid.
    untried = [ref for ref in needed if ref in secrets_by_id and secrets_by_id[ref].get("retrievable")]
    if untried:
        finding("secretRetrievalUntried", False,
                f"{len(untried)} credential(s) have a retrieval recipe that has not been run: "
                + ", ".join(untried[:3]) + ("..." if len(untried) > 3 else ""),
                "Each needs a data-plane read this tool has not attempted -- Key Vault get, or an "
                "APIM listSecrets. A missing grant surfaces when the step runs, not here.")

    created = {
        obj.get("name")
        for item in plan.get("items") or []
        if item.get("capabilityId") == "provider.create"
        for obj in (item.get("target") or {}).get("objects") or []
    }
    dangling = sorted({
        name
        for item in plan.get("items") or []
        # Only what will become a step. A blocking finding about an item no
        # phase will run stops a whole migration over work the operator was
        # going to apply themselves anyway.
        if item.get("status") in {"ready", "adapted"}
        and item.get("capabilityId") in AUTHORED_HERE
        for obj in (item.get("target") or {}).get("objects") or []
        for name in [obj.get("providerName")]
                    + [b.get("providerName") for b in obj.get("backendModels") or []]
        if name and name not in created
    })
    if dangling:
        finding(
            "danglingProvider", True,
            "Steps reference providers nothing in the plan creates: " + ", ".join(dangling),
            "Re-plan from a current inventory, or settle the items that register those providers.",
        )

    # Work the plan has already judged unappliable. `plan` detects it, explains
    # it and writes the reason on the object, and nothing read it back: the
    # condition surfaced as a step failing part-way through a phase, under a
    # builder's guess at a cause the plan could name exactly. A failed step stops
    # its phase, so one such object also costs every step queued behind it.
    #
    # Asked of `steps_for` rather than re-derived from the items, so the objects
    # checked are the objects that run. One no phase performs cannot fail a
    # phase, and blocking on it would stop a whole migration over work the
    # operator was going to apply by hand -- which `notExecutable` already names.
    incomplete = [
        (step, obj)
        for step in steps_for(plan)
        for obj in step.objects
        # Only an explicit false. The field is absent from most objects, and
        # reading absence as incomplete would block every plan there is.
        if obj.get("configurationComplete") is False
    ]
    if incomplete:
        finding(
            "incompleteObject", True,
            f"{len(incomplete)} object(s) the plan marked as not fully configurable: "
            + "; ".join(_incomplete_note(step, obj) for step, obj in incomplete[:3])
            + ("..." if len(incomplete) > 3 else ""),
            "Correct the source and collect again, or exclude the items named above to leave "
            "their objects out of the run. Re-planning the same inventory reproduces these, "
            "because each one is what the plan could make of what it was given. Applied as it "
            "stands, an object missing what its command requires fails its step and stops the "
            "rest of its phase; one the builder can part-write -- an `ip-filter` whose "
            "convertible ranges go through -- succeeds while carrying less than the source did.",
        )

    unbuildable: dict[str, list[str]] = {}
    for item in plan.get("items") or []:
        capability_id = item.get("capabilityId")
        if (item.get("status") in {"ready", "adapted"} and capability_id
                and (item.get("target") or {}).get("objects")
                and capability_id not in AUTHORED_HERE):
            unbuildable.setdefault(capability_id, []).append(item["id"])
    if unbuildable:
        finding(
            "notExecutable", False,
            "The plan contains work this tool cannot perform: "
            + ", ".join(f"{cid} ({len(ids)})" for cid, ids in sorted(unbuildable.items())),
            "Apply these by hand after the run, or they will simply be absent from the gateway.",
        )

    # The live checks run before the note that reports them. An acknowledgement
    # is a claim about work somebody did and a read is evidence about the state
    # it left, and where a prerequisite is readable the note says both -- which
    # it can only do if the reading is in hand by the time it is written.
    checked: list[dict[str, Any]] = []
    # Each reading carries the words for what was read, because "satisfied" is a
    # different sentence per prerequisite -- a role that is granted, a name that
    # is free -- and one phrase covering both would say neither.
    readings: dict[str, tuple[str, str]] = {}
    if runner and target_id:
        target = Target.parse(target_id)
        collision = _name_collision_check(target, runner)
        checked.extend(collision)
        grants, grant_reading = _role_grant_check(plan, target, runner)
        checked.extend(grants)
        # This tool performs prereq:name-collision itself, so its own check is
        # the reading: a clean one is the prerequisite discharged, and a read
        # that could not be performed establishes nothing either way.
        codes = {f["code"] for f in collision}
        if "nameCollision" in codes:
            readings["prereq:name-collision"] = (
                UNSATISFIED, "checked here: a Microsoft.ApiManagement/service has that name")
        elif "nameCollisionUnknown" not in codes:
            readings["prereq:name-collision"] = (
                SATISFIED, "checked here: no Microsoft.ApiManagement/service has that name")
        if grant_reading == SATISFIED:
            readings["prereq:foundry-rbac"] = (SATISFIED, "the role grant reads as present")
        elif grant_reading == UNSATISFIED:
            readings["prereq:foundry-rbac"] = (UNSATISFIED, "the role grant reads as absent")

    prerequisites = plan.get("prerequisites") or []
    if prerequisites:
        acknowledged = set((journal or {}).get("acknowledged") or [])
        message, remedy = _prerequisite_note(prerequisites, acknowledged, readings)
        finding("prerequisites", False, message, remedy)

    findings.extend(checked)
    return findings


def _prerequisite_note(
    prerequisites: list[dict[str, Any]], acknowledged: set[str],
    readings: dict[str, tuple[str, str]],
) -> tuple[str, str]:
    """The prerequisite list as it stands, not as it was planned.

    One line per prerequisite, marked with where it stands, so an operator
    working through them sees the outstanding set shrink. The acknowledged ones
    stay on the list rather than disappearing from it: they are what the
    migration depended on, and a run that ends with them invisible is a run
    nobody can audit afterwards.

    Where a live read exists it is printed beside the acknowledgement, never
    instead of it. An acknowledgement that a read contradicts is the case worth
    getting right -- somebody granted a role on the wrong principal, or on an
    account the plan does not name -- and resolving it to one word would hide
    whichever half the reader needed.
    """
    outstanding = [entry for entry in prerequisites if entry["id"] not in acknowledged]
    done = len(prerequisites) - len(outstanding)
    if not done:
        header = f"{len(prerequisites)} step(s) outside this tool, none acknowledged yet:"
    elif not outstanding:
        header = f"{len(prerequisites)} step(s) outside this tool, all acknowledged:"
    else:
        header = (f"{len(prerequisites)} step(s) outside this tool, {done} acknowledged, "
                  f"{len(outstanding)} outstanding:")

    lines = [header]
    contradicted = False
    # Outstanding first: it is the list somebody is working through, and the
    # acknowledged ones are a record rather than a thing to do.
    for entry in outstanding + [e for e in prerequisites if e["id"] in acknowledged]:
        state = "acknowledged" if entry["id"] in acknowledged else "outstanding"
        reading, said = readings.get(entry["id"], (None, ""))
        note = f" -- {said}" if said else ""
        if state == "acknowledged" and reading == UNSATISFIED:
            state, contradicted = "CONTRADICTED", True
            note = f" -- acknowledged, but {said}"
        lines.append(f"      {state:13} [{entry.get('owner')}] {entry['id']}: "
                     f"{entry.get('summary')}{note}")

    remedy = (
        "Acknowledge each with --acknowledge <id> once it is done, on its own or alongside any "
        "other apply flag. Acknowledgement normally does not gate writing: configuration can "
        "complete without proving runtime access. The exception is prereq:key-based-access "
        "on the explicit key opt-in: it gates execution of the entire keys phase."
    )
    if contradicted:
        remedy += (
            " A line marked CONTRADICTED was acknowledged here and reads otherwise on the "
            "resource -- the acknowledgement is a claim and the read is the evidence, so take "
            "the read, and see the finding naming what it found."
        )
    else:
        remedy += (
            " Where the grant is readable it is read as well -- see foundryRoleMissing -- and "
            "a line that disagrees with its acknowledgement is marked CONTRADICTED."
        )
    return "\n".join(lines), remedy


def _incomplete_note(step: Step, obj: dict[str, Any]) -> str:
    """One unappliable object, in the planner's own words.

    The reason is quoted rather than restated, because the plan knows it and a
    builder does not: `model policy set` can say only that an object names no
    model registration, where the plan can say which scope covered none.
    `fullConfigurationAt` comes with it, since the remedy usually starts at the
    policy document the element was read from.
    """
    label = _object_label(obj)
    where = f"{step.item_id} ({label})" if label else step.item_id
    reason = str(obj.get("incompleteReason") or "").strip()
    if not reason:
        # Two planner paths mark an object incomplete from empty settings alone
        # and write no reason. Reporting that silence beats quoting an empty
        # string, and naming a cause this check cannot see would be a guess.
        reason = "the plan marked it incomplete and said no more"
        if not obj.get("settings"):
            reason += "; it carries no settings"
    at = obj.get("fullConfigurationAt") or {}
    source = " ".join(str(part) for part in (at.get("policyId"), at.get("path")) if part)
    return f"{where}: {reason}" + (f" [{source}]" if source else "")


def _role_grant_check(
    plan: dict[str, Any], target: Target, runner: Runner
) -> tuple[list[dict[str, Any]], str | None]:
    """Whether the grants a prerequisite asks for are actually there.

    "Acknowledgement is recorded, not checked" was true and is the wrong
    bargain: a migration ran to the end with the gateway's identity holding no
    access to any Foundry account, every management read passing, and nothing
    to distinguish that from a finished job. The grant is readable, so it is
    read. Only once the gateway exists -- before the identity phase there is no
    principal, which is not the same as a missing grant.

    Returns the findings and what the reads established about the prerequisite
    as a whole, which is `None` for every case where they established nothing:
    no gateway yet, a denied read, a plan whose prerequisite names no scope. An
    absent reading has to stay distinguishable from a clean one, or the note
    that prints it says a grant is in place on the strength of a read that
    never happened.
    """
    scopes = [
        command["scope"]
        for entry in plan.get("prerequisites") or []
        if entry["id"] == "prereq:foundry-rbac"
        for command in entry.get("commands") or []
        if command.get("scope") and command.get("roleDefinitionId")
    ]
    if not scopes:
        return [], None
    roles = {
        command["roleDefinitionId"]
        for entry in plan.get("prerequisites") or []
        if entry["id"] == "prereq:foundry-rbac"
        for command in entry.get("commands") or []
        if command.get("roleDefinitionId")
    }
    shown = runner(["az", "aigateway", "show", *target.selectors, "-n", target.name,
                    "--query", "identity.principalId", "-o", "tsv"], None)
    principal = (shown.stdout or "").strip()
    if not shown.ok or not principal:
        return [], None

    ungranted: list[str] = []
    unread = 0
    for scope in scopes:
        listed = runner([
            "az", "role", "assignment", "list", "--assignee", principal, "--scope", scope,
            "--include-inherited", "--query", "[].roleDefinitionId", "-o", "json",
        ], None)
        if not listed.ok:
            # A read that failed says nothing about the grant, and reporting it
            # as missing would send someone to re-create one that is there.
            unread += 1
            continue
        assigned = listed.json() or []
        if not any(str(entry).rsplit("/", 1)[-1] in roles for entry in assigned):
            ungranted.append(scope)
    if ungranted:
        return [{
            "code": "foundryRoleMissing",
            "blocking": False,
            "message": (
                f"The gateway identity has no matching role on {len(ungranted)} account(s): "
                + ", ".join(ids.arm_name(scope) for scope in ungranted)
            ),
            "remedy": (
                "Run the commands on prereq:foundry-rbac. Until then the gateway is configured "
                "and cannot reach those accounts, and inference through it fails at runtime."
            ),
        }], UNSATISFIED
    # The prerequisite is one grant per account, so it is in place only when
    # every scope was read and every one of them carried the role. One scope
    # nobody could read leaves the whole thing unestablished.
    return [], None if unread else SATISFIED


def _needed_secret_refs(plan: dict[str, Any]) -> list[str]:
    found: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            if set(value) == {"$secretRef"}:
                found.append(value["$secretRef"])
                return
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    for item in plan.get("items") or []:
        if item.get("status") in {"ready", "adapted"}:
            walk(item.get("target") or {})
    return sorted(set(found))


def _name_collision_check(target: Target, runner: Runner) -> list[dict[str, Any]]:
    """A same-named legacy service is a live hazard, not a hypothetical.

    Several CLI commands dispatch by name without `--ids`, and in a migration the
    source APIM and the target gateway plausibly share a name.
    """
    result = runner([
        "az", "resource", "show", "--subscription", target.subscription,
        "-g", target.resource_group, "-n", target.name,
        "--resource-type", "Microsoft.ApiManagement/service", "-o", "json",
    ], None)
    if result.ok and result.json():
        return [{
            "code": "nameCollision", "blocking": True,
            "message": (
                f"A Microsoft.ApiManagement/service named {target.name!r} exists in the same "
                "resource group. Commands that dispatch by name could resolve to it."
            ),
            "remedy": "Use a different gateway name.",
        }]
    # A read that failed is not a name that is free. `az resource show` exits
    # non-zero for a missing resource and for a missing permission alike, and
    # treating the second as the first reports a check that never ran as a
    # clean one -- on the question of whether commands could hit the source
    # APIM instead of the target.
    noise = f"{result.stderr} {result.stdout}".lower()
    if not result.ok and not any(
        token in noise for token in ("resourcenotfound", "not found", "could not be found")
    ):
        return [{
            "code": "nameCollisionUnknown", "blocking": False,
            "message": (
                f"Whether a Microsoft.ApiManagement/service named {target.name!r} already exists "
                f"could not be established: {(result.stderr or result.stdout).strip()[:200]}"
            ),
            "remedy": (
                "Check by hand with `az resource show --resource-type "
                "Microsoft.ApiManagement/service`, then acknowledge prereq:name-collision."
            ),
        }]
    return []


# ------------------------------------------------------------------- journal


def new_journal(plan: dict[str, Any]) -> dict[str, Any]:
    return {
        "schemaVersion": SCHEMA_VERSION,
        "kind": "apimMigrationJournal",
        "target": (plan.get("target") or {}).get("resourceId"),
        "source": (plan.get("source") or {}).get("resourceId"),
        "startedAt": _now(),
        "updatedAt": _now(),
        "acknowledged": [],
        "phases": {},
        "steps": [],
    }


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _has_key_create_steps(steps: list[Step]) -> bool:
    return any(step.capability_id == "key.create" for step in steps)


def steps_for(plan: dict[str, Any]) -> list[Step]:
    """Executable steps, in dependency order."""
    steps: list[Step] = []
    for item in plan.get("items") or []:
        if item.get("status") not in {"ready", "adapted"}:
            continue
        capability_id = item.get("capabilityId")
        target = item.get("target") or {}
        if not capability_id or not target.get("objects"):
            continue
        phase = PHASE_FOR_CAPABILITY.get(capability_id)
        if not phase or capability_id not in AUTHORED_HERE:
            # Planned, but this tool cannot perform it. Surfaced by preflight as
            # manual work rather than becoming a step that fails at execution.
            continue
        objects = [dict(obj) for obj in target["objects"]]
        if item.get("decision") is not None:
            # A step may need the decision itself, not just the objects it shaped
            # at planning time -- which identity to assign, for instance.
            for obj in objects:
                obj.setdefault("decision", item["decision"])
        steps.append(Step(item_id=item["id"], capability_id=capability_id, phase=phase,
                          objects=objects))
    return sorted(steps, key=lambda step: PHASES.index(step.phase))


def unperformable_phase(item: dict[str, Any]) -> str | None:
    """The phase this item's work belongs to, when nothing here can build it.

    One predicate, because `plan` states this on the item and `apply` reports it
    on the phase. Two copies of it drifted once already -- the plan counted work
    as ready that a phase then ran no steps for.
    """
    capability_id = item.get("capabilityId") or ""
    phase = PHASE_FOR_CAPABILITY.get(capability_id)
    if (phase and item.get("status") in {"ready", "adapted"}
            and (item.get("target") or {}).get("objects")
            and capability_id not in AUTHORED_HERE):
        return phase
    return None


def unperformable_for(plan: dict[str, Any]) -> list[dict[str, str]]:
    """Planned work this tool has no builder for, by phase.

    These never become steps, so a phase holding nothing else has none at all --
    `--next-phase` passes over it and its content silently never happens. Named
    here so the phase checklist can still carry it.
    """
    out = []
    for item in plan.get("items") or []:
        phase = unperformable_phase(item)
        if phase:
            out.append({"itemId": item["id"], "capabilityId": item["capabilityId"], "phase": phase})
    return out


# ------------------------------------------------------------------ executor


class Executor:
    def __init__(
        self,
        plan: dict[str, Any],
        inventory: dict[str, Any],
        journal: dict[str, Any],
        *,
        runner: Runner | None = None,
        progress: Callable[[str], None] | None = None,
        arm_client: Any = None,
        execute: bool = False,
        skip_rehearsal: bool = False,
    ) -> None:
        self.plan = plan
        self.inventory = inventory
        self.journal = journal
        self.runner = runner or _run
        self.progress: Callable[[str], None] = progress or (lambda _message: None)
        self.arm = arm_client
        # Writes are consequential and there is no transaction, so a run is a
        # rehearsal unless asked otherwise.
        self.execute = execute
        self.skip_rehearsal = skip_rehearsal
        # Why a model lookup came back empty, keyed by (provider, model).
        # None means established as absent; a string is the reason the question
        # could not be answered.
        self._lookup_failures: dict[tuple[str | None, str | None], str | None] = {}
        # What each temporary payload file holds, in a form fit to print, keyed
        # by the path the command names. Written where the file is, because
        # that is the last point the payload is still the builder's own shape
        # rather than the resolved one.
        self._payloads: dict[str, Any] = {}
        self.target = Target.parse((plan.get("target") or {}).get("resourceId") or "")
        self.secrets = {entry["id"]: entry for entry in inventory.get("secrets") or []}

    # -- phases ---------------------------------------------------------

    def phase_complete(self, phase: str) -> bool:
        """Derived, never stored.

        A phase is complete when every step in it is done. Trusting a stored flag
        let a rehearsal -- which verifies nothing -- mark a phase done, so the
        execute pass skipped it and built on a gateway that was never created.

        "Done" includes a step this tool wrote but cannot read back. Requiring
        verification it is incapable of performing left the run stuck on a step
        that had in fact succeeded.
        """
        steps = [step for step in steps_for(self.plan) if step.phase == phase]
        if not steps:
            return True
        done = self.verified()
        return all(step.item_id in done for step in steps)

    def verified(self) -> set[str]:
        return {entry["itemId"] for entry in self.journal.get("steps") or []
                if entry.get("status") in {"verified", "unverified"}}

    def unverified(self) -> set[str]:
        return {entry["itemId"] for entry in self.journal.get("steps") or []
                if entry.get("status") == "unverified"}

    def rehearsed(self, phase: str) -> bool:
        return phase in (self.journal.get("rehearsals") or {})

    def next_phase(self) -> str | None:
        for phase in PHASES:
            steps = [step for step in steps_for(self.plan) if step.phase == phase]
            if steps and not self.phase_complete(phase):
                return phase
        return None

    def unperformable(self, phase: str) -> list[dict[str, str]]:
        """Work belonging to this phase that this tool cannot carry out.

        A phase reports on the steps it ran, so work it has no builder for is
        absent from that report. Running `policies` and being told only that it
        was rehearsed reads as the phase being covered, when the content-safety
        and token-limit items in it will simply never happen. Named here so the
        phase can say what it is leaving behind.
        """
        return [{"itemId": entry["itemId"], "capabilityId": entry["capabilityId"]}
                for entry in unperformable_for(self.plan) if entry["phase"] == phase]

    def run_phase(self, phase: str) -> list[Step]:
        if phase not in PHASES:
            raise ApplyError(f"unknown phase {phase!r}; expected one of {', '.join(PHASES)}")
        if self.execute and not self.rehearsed(phase) and not self.skip_rehearsal:
            raise ApplyError(
                f"phase {phase!r} has not been rehearsed. Run it without --execute first to see "
                "the commands, or pass --skip-rehearsal to go straight to writing."
            )
        steps = [step for step in steps_for(self.plan) if step.phase == phase]
        if (self.execute and _has_key_create_steps(steps)
                and KEY_ACCESS_PREREQUISITE not in (self.journal.get("acknowledged") or [])):
            raise ApplyError(KEY_ACCESS_REQUIREMENT)
        for index, step in enumerate(steps, 1):
            # Every object is a serial round trip, and a phase of a dozen takes
            # minutes. Silence for that long is indistinguishable from a hang.
            self.progress(f"{phase} {index}/{len(steps)}: {step.item_id}")
            self.run_step(step)
            self.progress(f"{phase} {index}/{len(steps)}: {step.item_id} -- {step.status}")
            if step.status in STUCK:
                # Stop this phase rather than building on an unestablished state.
                break

        if not self.execute:
            # A rehearsal made no history. It records only that it happened, so
            # the execute pass can tell it was reviewed.
            self.journal.setdefault("rehearsals", {})[phase] = _now()
        else:
            self.journal.setdefault("phases", {})[phase] = {
                "status": "complete" if self.phase_complete(phase) else "stopped",
                "at": _now(),
                "steps": len(steps),
            }
        self._save()
        return steps

    # -- steps ----------------------------------------------------------

    def run_step(self, step: Step) -> Step:
        """Run every object this item produces, stopping at the first that sticks.

        One item can create several objects -- an API with two models publishes
        two aliases -- so executing only the first would quietly under-provision.
        """
        previous = next((s for s in self.journal["steps"] if s["itemId"] == step.item_id), None)
        digest = _objects_digest(step.objects)
        if previous and previous.get("status") == "verified":
            if previous.get("objectsDigest") in (None, digest):
                step.status, step.detail = "verified", "already recorded as verified"
                return step
            # The item kept its id but now asks for something else, so the old
            # verification was of a different thing and proves nothing about this.
            step.detail = "re-checking: the plan now asks for something different"

        outcomes: list[str] = []
        details: list[str] = []
        for obj in step.objects:
            status, detail, argv, payloads = self._run_object(step, obj)
            outcomes.append(status)
            if argv:
                step.commands.append(argv)
                step.payloads.append(payloads)
                if not step.argv:
                    step.argv = argv
            if detail:
                # Named, because the outcomes differ per object: "2/2 objects:
                # already present" printed above a create command left nobody
                # able to say which object the command was for.
                label = _object_label(obj)
                details.append(f"{label}: {detail}" if label else detail)
            if status in STUCK:
                break

        for bad in ("mutationUnknown", "failed", "conflict", "unverified"):
            if bad in outcomes:
                step.status = bad
                break
        else:
            step.status = "planned" if "planned" in outcomes else "verified"
        step.detail = "; ".join(dict.fromkeys(details))[:400]
        if len(step.objects) > 1:
            step.detail = f"{len(outcomes)}/{len(step.objects)} objects: {step.detail}"
        if self.execute:
            self._record(step)
        return step

    def _run_object(self, step: Step, obj: dict[str, Any]
                    ) -> tuple[str, str, list[str], dict[str, Any]]:
        desired = _DESIRED.get(step.capability_id, lambda _e, o: o)(self, obj)
        # The settled decision, which `steps_for` writes onto every object of an
        # item that carries one so a builder can reach it. It is this tool's own
        # annotation and no field of the target, so no read returns it and
        # holding an object to it reports every one of them as diverging. That
        # was invisible while the answer to a divergence was "write it again";
        # now that the answer is "do not overwrite what is there", it would stop
        # the toolServers phase on a server that is exactly as planned.
        if isinstance(desired, dict) and "decision" in desired:
            desired = {key: value for key, value in desired.items() if key != "decision"}
        note = "".join(
            f"; its {subject} is write-only and was not read back"
            for subject in _write_only_subjects(obj)
        )

        # What the source carried and the target has no field for. Said on the
        # step, because "verified" is otherwise read as the whole policy having
        # moved: a token limit whose hourly quota did not travel is a different
        # policy from the one APIM was enforcing.
        unmapped = obj.get("unmappedAttributes") or {}
        if unmapped:
            note += (
                "; the source also set "
                + ", ".join(f"{name}={value}" for name, value in sorted(unmapped.items()))
                + ", which the target has no equivalent for"
            )

        # Verification establishes what a read can carry, and says which fields
        # that excludes rather than quietly narrowing what "verified" covers.
        unreadable = [
            field for field in _NOT_RETURNED.get(step.capability_id, ())
            if isinstance(desired, dict) and field in desired
        ]
        if unreadable:
            desired = {k: v for k, v in desired.items() if k not in unreadable}
            note += f"; {', '.join(unreadable)} is not returned by a read and was not compared"

        # Whatever is left has to constrain something. If dropping the unreadable
        # fields -- or the plan itself -- leaves nothing to check, a read-back
        # proves only that an object is there, and saying "verified" would be a
        # claim about its configuration that nothing established.
        checkable = _comparable(desired)
        if not checkable:
            note += "; nothing in this object can be checked against a read"

        # Read first, and build second. Building resolves credentials, so doing it
        # up front would read a secret for a step that turns out to need no write
        # at all -- the commonest case on a re-run.
        try:
            observed = self._read(step, obj)
        except (ApplyError, ResolveError) as exc:
            return "failed", str(exc), [], {}
        if observed is not None:
            settled = _already_there(step.capability_id, desired, observed, checkable, note)
            if settled:
                return (*settled, {})

        try:
            argv, files = self._build(step, obj)
        except (ApplyError, ResolveError) as exc:
            return "failed", str(exc), [], {}
        redacted = _redact(argv, files)
        payloads = self._payload_map(argv)
        try:
            if not self.execute:
                return "planned", "dry run; not executed", redacted, payloads

            result = self.runner(argv, None)
            if not result.ok:
                refused = (result.stderr or result.stdout).strip()[:300]
                # The read that preceded this write established nothing, so a
                # refusal is either a real failure or that read having been
                # wrong -- a control-plane read that could not be performed and
                # one that found nothing arrive here the same way, as None. A
                # name already taken looks exactly like that, and the refusal it
                # earns names the command rather than the object that is already
                # there. Asking again costs one call, and is the difference
                # between a phase that converges and one that re-sends the same
                # rejected create on every run.
                settled = None
                if observed is None:
                    again = self._read(step, obj)
                    if again is not None:
                        settled = _already_there(
                            step.capability_id, desired, again, checkable, note)
                # Only an answer the second read established. "Present, and
                # nothing in it could be compared" counts as done elsewhere,
                # which it is not when the write it would stand for was refused.
                if settled and settled[0] in {"verified", "conflict"}:
                    return (settled[0], f"{settled[1]} (the write was refused: {refused})",
                            redacted, payloads)
                return "failed", refused, redacted, payloads

            observed = self._read(step, obj)
            if observed is None:
                if step.capability_id not in _READERS:
                    # The write succeeded and this tool has no way to read it
                    # back. That is not the same as not knowing whether it
                    # happened, and conflating them blocked the phase forever.
                    return ("unverified",
                            "written, but this tool cannot read it back to confirm it",
                            redacted, payloads)
                return ("mutationUnknown",
                        "the write returned success but the object could not be read back",
                        redacted, payloads)
            if not checkable:
                return ("unverified", "written, and read back; nothing in it could be "
                        "compared against the plan" + note, redacted, payloads)
            if _matches(desired, observed):
                return "verified", "created and read back" + note, redacted, payloads
            return "failed", _mismatch(desired, observed), redacted, payloads
        finally:
            for path in files:
                # The printable copy goes with the file it describes: the run
                # holds one per object it builds, and only the step that is
                # about to display it still needs it.
                self._payloads.pop(path, None)
                try:
                    os.unlink(path)
                except OSError:
                    pass

    # -- command construction -------------------------------------------

    def _build(self, step: Step, obj: dict[str, Any]) -> tuple[list[str], list[str]]:
        builder = _BUILDERS.get(step.capability_id)
        if not builder:
            raise ApplyError(f"no command builder for {step.capability_id}")
        argv, files = builder(self, step, obj)
        # The capability catalogue says which options the command requires. An
        # argv missing one would be rejected by the CLI with a less useful
        # message, after the step had already been counted as attempted.
        required = _REQUIRED_FLAGS.get(step.capability_id) or []
        supplied = set(argv)
        if step.capability_id == "alias.create" and "--backend-models" in supplied:
            supplied.add("--backend-model")
        missing = [flag for flag in required if f"--{flag}" not in supplied]
        if missing:
            for path in files:
                try:
                    os.unlink(path)
                except OSError:
                    pass
            raise ApplyError(
                f"{step.item_id} cannot be built: the plan supplies no "
                + ", ".join(f"--{flag}" for flag in missing)
                + ". Re-collect the inventory, or settle the item that provides it."
            )
        return argv, files

    def _read(self, step: Step, obj: dict[str, Any]) -> dict[str, Any] | None:
        reader = _READERS.get(step.capability_id)
        if not reader:
            return None
        argv = reader(self, step, obj)
        result = self.runner(argv, None)
        return result.json() if result.ok else None

    def _model_resource_id(self, provider: str | None, model: str | None) -> str | None:
        """Read a registered model's ARM id from the gateway.

        Records why a lookup came back empty. The caller turns None into "no
        such model, run the models phase first", which is a diagnosis -- and
        the wrong one if the read failed for an access or transport reason,
        sending the operator to re-run a phase that had already worked.
        """
        if not provider or not model:
            return None
        result = self.runner([
            "az", "aigateway", "model", "show", *self.target.selectors,
            "--gateway-name", self.target.name, "--provider-name", provider,
            "-n", model, "--query", "id", "-o", "tsv",
        ], None)
        value = (result.stdout or "").strip()
        if result.ok and value and value != "null":
            return value
        noise = f"{result.stderr} {result.stdout}".lower()
        absent = any(
            token in noise for token in ("notfound", "not found", "could not be found")
        ) or (result.ok and not value)
        self._lookup_failures[(provider, model)] = None if absent else (
            (result.stderr or result.stdout).strip()[:200] or "the read returned no id"
        )
        return None

    def _json_file(self, payload: dict[str, Any] | list[dict[str, Any]]) -> str:
        """Write a structured argument out, resolving any credential just in time.

        Secrets reach `az` only as `@file` with mode 0600, never as scalar flags,
        because scalar flags expose values in process arguments.
        """
        # Kept before the resolution, not after. The resolved copy is the only
        # thing that ever holds a real credential, and it goes straight to the
        # file; what a rehearsal prints is taken from the builder's own payload
        # and cannot reach it.
        shown = _shown_payload(payload)
        resolved = self._resolve_secrets(payload)
        handle, path = tempfile.mkstemp(suffix=".json")
        os.close(handle)
        os.chmod(path, 0o600)
        Path(path).write_text(json.dumps(resolved), encoding="utf-8")
        self._payloads[path] = shown
        return path

    def _payload_map(self, argv: list[str]) -> dict[str, Any]:
        """Which flag of this command carries which payload, for display.

        Read off the built argv rather than returned by each builder: a builder
        already writes `--foundry @{path}` side by side, and asking every one of
        them to hand the pairing back is a second thing to remember and a second
        place for it to be forgotten.
        """
        pairs: dict[str, Any] = {}
        for index, part in enumerate(argv):
            if index and part.startswith("@") and part[1:] in self._payloads:
                pairs[argv[index - 1]] = self._payloads[part[1:]]
        return pairs

    def _resolve_secrets(self, value: Any) -> Any:
        if isinstance(value, dict):
            if set(value) == {"$secretRef"}:
                ref = self.secrets.get(value["$secretRef"])
                if not ref:
                    raise ApplyError(f"{value['$secretRef']} is not in the inventory")
                if not self.execute:
                    return "<resolved at apply time>"
                if not self.arm:
                    raise ApplyError("no ARM client available to resolve a credential")
                return resolve_secret(self.arm, ref)
            if set(value) == {OPENAPI_MARKER}:
                return self._exported_spec(value[OPENAPI_MARKER])
            _refuse_placeholders(value)
            return {key: self._resolve_secrets(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._resolve_secrets(item) for item in value]
        return value

    def _exported_spec(self, request: dict[str, Any]) -> dict[str, Any]:
        """One REST API's OpenAPI contract, as a tool-server source takes it.

        The only resolution in this tool that leaves the management plane, and
        it is here because APIM gives no other way: `ApiExport_Get` at
        2025-09-01-preview takes five formats, every one of them writes the
        document to a storage blob, and the answer is a SAS URI valid for five
        minutes. That URI cannot be the `specSource` -- it is a credential, and
        it has expired long before the gateway would re-read it -- so the
        document is fetched here and sent inline, once, in the payload.

        Two rules bound it. The ARM read must be addressed to ARM, checked
        before the token is attached, because this method is handed a URL out
        of the plan file and a plan is a file somebody can edit: an unchecked
        one would send the operator's management token wherever it said. The
        fetch of the link that comes back carries no credential of ours at all
        -- see `arm.fetch_document`.

        A rehearsal resolves nothing. It is a dry run, the export costs a
        request and returns a credential, and what it would produce is a
        megabyte of base64 that tells a reviewer less than the marker does.
        """
        api = request.get("apiName") or "the source API"
        if not self.execute:
            return {"type": "inline", "contentBase64": EXPORTED_AT_APPLY_TIME}
        if not self.arm:
            raise ApplyError(
                f"no ARM client available to export the OpenAPI contract of {api}"
            )
        url = str(request.get("url") or "")
        _refuse_foreign_arm_url(url, self.arm.endpoint, api)
        # `export=true` is honoured only when the request does not ask for
        # `application/json`. With this client's default Accept, ARM answers
        # the plain API resource -- `id`, `name`, `properties`, `type`, no link
        # anywhere -- and the export is silently not performed, so no path into
        # the body can find one. Asking for `*/*` is what the recipe's own
        # `az rest` form sends, and it is the shape `valuePath` describes.
        response = self.arm.request("GET", url, accept="*/*")
        if not response.ok:
            raise ApplyError(
                f"the OpenAPI export of {api} failed: {arm_mod.error_message(response)}"
            )
        # The recipe says where the link is and `collect` wrote it down; reading
        # somewhere else instead is how this came to look for `$.value.link`,
        # which is the shape the published spec documents and not the one
        # 2025-09-01-preview answers with. A live export returns `{"link": ...}`
        # flat, so the hardcoded path found nothing and the step failed with
        # "returned no link" for an export that had in fact succeeded.
        path = str(request.get("valuePath") or "$.link")
        link = _read_path(response.body, path)
        if not link:
            raise ApplyError(
                f"the OpenAPI export of {api} answered without a link at {path}, so there is no "
                f"document to register. The response carried {_top_level_keys(response.body)}."
            )
        try:
            document = _openapi_document(arm_mod.fetch_document(link), api)
        except arm_mod.DocumentError as exc:
            raise ApplyError(f"the OpenAPI contract of {api} could not be read: {exc}") from exc
        encoded = base64.b64encode(
            json.dumps(document, ensure_ascii=False).encode("utf-8")
        ).decode("ascii")
        return {"type": "inline", "contentBase64": encoded}

    # -- journal --------------------------------------------------------

    def _record(self, step: Step) -> None:
        entry = step.to_dict()
        entry["at"] = _now()
        entry["objectsDigest"] = _objects_digest(step.objects)
        existing = next((s for s in self.journal["steps"] if s["itemId"] == step.item_id), None)
        if existing:
            self.journal["steps"][self.journal["steps"].index(existing)] = entry
        else:
            self.journal["steps"].append(entry)
        self.journal["updatedAt"] = _now()

    def _save(self) -> None:
        path = self.journal.get("_path")
        if path:
            payload = {k: v for k, v in self.journal.items() if not k.startswith("_")}
            Path(path).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


# ------------------------------------------------------------------ builders


def _gateway_create(executor: Executor, step: Step, obj: dict[str, Any]) -> tuple[list[str], list[str]]:
    spec = obj
    location = spec.get("location") or (executor.inventory.get("service") or {}).get("location")
    if not location:
        raise ApplyError("the gateway needs a location and the inventory records none")
    return ([
        "az", "aigateway", "create", *executor.target.selectors,
        "-n", executor.target.name, "--location", location, "-o", "json",
    ], [])


def _identity_assign(executor: Executor, step: Step, obj: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Assign the identity the providers will authenticate as.

    Reusing the source's user-assigned identity carries its existing backend
    grants; a system-assigned one is a new principal that must be granted.
    """
    argv = [
        "az", "aigateway", "identity", "assign", *executor.target.selectors,
        "-n", executor.target.name,
    ]
    user_assigned = _identity_choice(obj)
    if user_assigned:
        argv += ["--user-assigned", *user_assigned]
    else:
        argv += ["--system-assigned", "true"]
    return argv + ["-o", "json"], []


def _display_name(spec: dict[str, Any], what: str) -> str:
    """The title the service will not create a provider or a model without.

    Both `model-provider create` and `model create` are rejected with
    "(ValidationError) The displayName property is required" when the flag is
    absent, so omitting it is not a sparser registration -- it is a phase that
    cannot complete a single object. Refused here rather than sent: the
    service's message names no plan item, and an operator reading it off a
    stopped phase has nothing to go on.
    """
    value = str(spec.get("displayName") or "").strip()
    if not value:
        raise ApplyError(
            f"`{spec.get('name')}` carries no display name, and the service rejects a {what} "
            'created without one -- "The displayName property is required". The planner titles '
            "every provider and model it builds, so re-plan from a current inventory."
        )
    return value


def _provider_create(executor: Executor, step: Step, obj: dict[str, Any]) -> tuple[list[str], list[str]]:
    spec = obj
    kind = spec.get("kind") or "Custom"
    # Before the settings are written out, so a refused step leaves no file
    # behind.
    display_name = _display_name(spec, "model provider")
    settings = spec.get("foundry") if kind == "Foundry" else spec.get("custom")
    path = executor._json_file(settings or {})
    flag = "--foundry" if kind == "Foundry" else "--custom"
    return ([
        "az", "aigateway", "model-provider", "create", *executor.target.selectors,
        "--gateway-name", executor.target.name, "-n", spec["name"],
        "--display-name", display_name,
        "--kind", kind, flag, f"@{path}", "-o", "json",
    ], [path])


def _model_create(executor: Executor, step: Step, obj: dict[str, Any]) -> tuple[list[str], list[str]]:
    spec = obj
    provider = spec.get("providerName")
    if not provider:
        raise ApplyError(f"{step.item_id} does not say which provider to register under")
    # Before the deployment config is written, so a refused step leaves no file
    # behind. `--supported-endpoints` omitted does not mean "no routes", it
    # means the gateway's default -- which registered models nothing
    # established could serve. The planner no longer builds such an object.
    if not spec.get("supportedEndpoints"):
        raise ApplyError(
            f"`{spec.get('name')}` has no supported endpoints, so `model create` would fall back "
            "to the gateway's default route for a model nothing established it can serve."
        )
    display_name = _display_name(spec, "model")
    path = executor._json_file(spec.get("deploymentConfig") or {})
    argv = [
        "az", "aigateway", "model", "create", *executor.target.selectors,
        "--gateway-name", executor.target.name, "--provider-name", provider,
        "-n", spec["name"], "--display-name", display_name,
        "--deployment-config", f"@{path}",
    ]
    if spec.get("apiFormat"):
        argv += ["--api-format", spec["apiFormat"]]
    # `--supported-endpoints` takes space-separated values, not a repeatable
    # flag: repeating it keeps only the last, which silently registered a model
    # on one route when the plan asked for several.
    argv += ["--supported-endpoints", *spec["supportedEndpoints"]]
    return argv + ["-o", "json"], [path]


def _cli_can_write_alias_conditions(version: str) -> bool:
    # Conditional routing starts with the release documented by lab 27.
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:(a|b|rc)(\d+))?", version)
    if not match:
        return False
    major, minor, patch, stage, number = match.groups()
    return (int(major), int(minor), int(patch), ("a", "b", "rc", None).index(stage),
            int(number or 0)) >= (1, 0, 0, 1, 36)


def _alias_backend_arg(backend: dict[str, Any]) -> str:
    body = (f"resource-id:{backend['resourceId']},priority:{backend['priority']},"
            f"weight:{backend['weight']}")
    if "when" in backend:
        # AAZ shorthand escapes an embedded single quote with a trailing slash.
        when = backend["when"].replace("'", "'/")
        body += f",when:'{when}'"
    return "{" + body + "}"


def _alias_set(executor: Executor, step: Step, obj: dict[str, Any]) -> tuple[list[str], list[str]]:
    spec = obj
    # `model-alias set` is the one documented create-or-update, which is what
    # makes an alias step safe to repeat.
    argv = [
        "az", "aigateway", "model-alias", "set", *executor.target.selectors,
        "--gateway-name", executor.target.name, "-n", _alias_name(spec),
        "--routing-name", spec["routingName"],
    ]
    backends = []
    for backend in spec.get("backendModels") or []:
        # A model's ARM id only exists once the models phase has created it, so it
        # is read from the gateway here rather than guessed at planning time.
        resource_id = backend.get("resourceId") or executor._model_resource_id(
            backend.get("providerName"), backend.get("modelName")
        )
        if not resource_id and not executor.execute:
            # Nothing has been created in a rehearsal, so an unresolved id is
            # expected rather than a fault. Showing the shape is the useful thing.
            # Space-free: this sits inside a shorthand object, where a space
            # ends the token and would make the rehearsed command unusable if
            # an operator pasted it.
            # Qualified by provider: a pooled alias fronts the same model name in
            # several accounts, and an unqualified placeholder showed the
            # operator what looked like the same backend listed twice.
            resource_id = (f"<resolved-at-apply-time:{backend.get('providerName')}"
                           f"/{backend.get('modelName')}>")
        if not resource_id:
            why = executor._lookup_failures.get(
                (backend.get("providerName"), backend.get("modelName"))
            )
            raise ApplyError(
                f"{step.item_id}: could not resolve a model named {backend.get('modelName')!r} "
                f"under provider {backend.get('providerName')!r}: {why}"
                if why else
                f"{step.item_id}: no registered model named {backend.get('modelName')!r} under "
                f"provider {backend.get('providerName')!r}; run the models phase first"
            )
        target = {"resourceId": resource_id, "priority": backend.get("priority", 0),
                  "weight": backend.get("weight", 100)}
        if backend.get("when") is not None:
            try:
                target["when"] = alias_condition(backend["when"])
            except ValueError as exc:
                raise ApplyError(f"{step.item_id}: {exc}") from exc
        backends.append(target)
    # az.cmd re-parses arguments as a shell command. Keep CEL metacharacters
    # out of the batch invocation, just like other structured payloads.
    if any("when" in backend for backend in backends) and (
        (az_executable() or "").lower().endswith((".cmd", ".bat"))
    ):
        path = executor._json_file(backends)
        return argv + ["--backend-models", f"@{path}", "-o", "json"], [path]
    for backend in backends:
        argv += ["--backend-model", _alias_backend_arg(backend)]
    return argv + ["-o", "json"], []


def _mcp_create(executor: Executor, step: Step, obj: dict[str, Any]) -> tuple[list[str], list[str]]:
    spec = obj
    endpoints = spec.get("endpoints") or []
    if not endpoints:
        # A tool server with no source serves nothing, and the CLI says as much
        # ("at least one source is required") in its own words rather than in
        # the plan's. The plan knows why there is none -- a REST contract APIM
        # will not export -- and preflight blocks on that before here; this
        # answers for a run that got past it.
        raise ApplyError(
            f"{step.item_id} shapes no tool-server source, so there is nothing to register. "
            f"See the item's `incompleteReason`: {obj.get('incompleteReason') or 'none given'}"
        )
    path = executor._json_file(endpoints)
    return ([
        "az", "aigateway", "mcp", "create", *executor.target.selectors,
        "--gateway-name", executor.target.name, "-n", spec["name"],
        "--endpoints", f"@{path}", "-o", "json",
    ], [path])


# What the counter decision means in the target's own terms. APIM partitions by
# an arbitrary expression; the gateway partitions by these dimensions, or by
# nothing at all -- one pooled counter for every caller.
_COUNTER_DIMENSIONS: dict[str, list[str]] = {
    "identity": ["identity"],
    "ipaddress": ["ipAddress"],
    "identity+ipaddress": ["identity", "ipAddress"],
    "pooled": [],
}


def _counter_dimensions(obj: dict[str, Any]) -> list[str]:
    """The counter dimensions this policy is applied with.

    The decision governs. Without one the source counter key was a literal
    rather than an expression, which is one counter for everyone -- pooled.
    """
    decision = str(obj.get("decision") or "").strip().lower()
    if decision in _COUNTER_DIMENSIONS:
        return _COUNTER_DIMENSIONS[decision]
    if decision:
        raise ApplyError(
            f"{decision!r} is not a counter the target can partition by; expected one of "
            + ", ".join(sorted(_COUNTER_DIMENSIONS))
        )
    return []


# APIM says allow or forbid; the gateway's CLI takes Allow or Deny. Capitalising
# the source word produced `Forbid`, which the CLI rejects -- the one value an
# IP filter is most likely to carry, since an allow-list is rarer than a block.
_IP_FILTER_ACTIONS = {"allow": "Allow", "forbid": "Deny", "deny": "Deny"}

# An OTLP exporter sends one or more signals, each to its own endpoint. The
# service requires at least one and says so only when the write is attempted:
# "OpenTelemetry requires at least one of metricsEndpoint, logsEndpoint, or
# tracesEndpoint".
_OTLP_ENDPOINTS = ("metricsEndpoint", "logsEndpoint", "tracesEndpoint")


def _ip_filter_action(action: Any) -> str:
    key = str(action or "allow").strip().lower()
    if key not in _IP_FILTER_ACTIONS:
        raise ApplyError(
            f"{action!r} is not an IP filter action this tool can translate; APIM writes `allow` "
            "or `forbid`."
        )
    return _IP_FILTER_ACTIONS[key]


def _model_policy_set(executor: Executor, step: Step, obj: dict[str, Any]) -> tuple[list[str], list[str]]:
    """One model's token limit.

    The gateway holds this on a model registration, so the plan has already
    expanded the source scope -- an API, a product, the service -- into one
    object per model it covered.
    """
    if not obj.get("modelName") or not obj.get("providerName"):
        raise ApplyError(
            "this policy names no model registration to attach to. The plan expands a policy's "
            "scope into the models it covers; re-plan from a current inventory."
        )
    if obj.get("type") != "tokenLimit":
        raise ApplyError(
            f"no model-policy mapping for a {obj.get('type')!r} policy; only tokenLimit is built here."
        )
    settings = obj.get("settings") or {}
    count = settings.get("count")
    if not count:
        raise ApplyError("the plan supplies no token count for this policy")
    argv = [
        "az", "aigateway", "model", "policy", "set", *executor.target.selectors,
        "--gateway-name", executor.target.name,
        "-n", obj["modelName"], "--provider-name", obj["providerName"],
        "--token-limit", str(count),
        "--token-period", str(settings.get("period") or "minute"),
    ]
    dimensions = _counter_dimensions(obj)
    if dimensions:
        argv += ["--token-counter-key", *dimensions]
    return argv + ["-o", "json"], []


def _policy_set(executor: Executor, step: Step, obj: dict[str, Any]) -> tuple[list[str], list[str]]:
    """The gateway-wide baseline on the default workspace."""
    settings = obj.get("settings") or {}
    kind = obj.get("type")
    scope = [*executor.target.selectors, "--gateway-name", executor.target.name]

    def command(verb: str, *flags: str) -> tuple[list[str], list[str]]:
        return ["az", "aigateway", "policy", verb, *scope, *flags, "-o", "json"], []

    if kind == "requestRateLimit":
        calls = settings.get("callsPerPeriod")
        if not calls:
            raise ApplyError("the plan supplies no call count for this rate limit")
        flags = ["--calls-per-period", str(calls)]
        if settings.get("periodSeconds"):
            flags += ["--period-seconds", str(settings["periodSeconds"])]
        for dimension in _counter_dimensions(obj):
            flags += ["--rate-counter-key", dimension]
        return command("set-rate-limit", *flags)
    if kind == "tokenLimit":
        count = settings.get("count")
        if not count:
            raise ApplyError("the plan supplies no token count for this policy")
        flags = ["--token-limit", str(count),
                 "--token-period", str(settings.get("period") or "minute")]
        for dimension in _counter_dimensions(obj):
            flags += ["--token-counter-key", dimension]
        return command("set-token-limit", *flags)
    if kind == "ipFilter":
        ranges = settings.get("ranges") or []
        if not ranges:
            raise ApplyError(
                "an IP filter with no addresses would allow or deny nothing; the plan carries no "
                "ranges for it. Re-collect the inventory, or apply this one by hand."
            )
        return command("set-ip-filter", "--action", _ip_filter_action(settings.get("action")),
                       "--allowed-ips", *[str(entry) for entry in ranges])
    raise ApplyError(f"no gateway-wide mapping for a {kind!r} policy")


def _is_master_key(obj: dict[str, Any]) -> bool:
    return is_master_subscription(obj) or is_master_subscription({
        "id": (obj.get("replaces") or {}).get("subscriptionId"),
    })


def _api_key_create(executor: Executor, step: Step, obj: dict[str, Any]) -> tuple[list[str], list[str]]:
    """A gateway data-plane key.

    No value is imported or printed: APIM's key cannot move, so this creates a
    new one and the caller is re-keyed from `api-key list-secrets`, which only
    the operator runs.
    """
    if not obj.get("name"):
        raise ApplyError("the plan supplies no name for this key")
    if _is_master_key(obj):
        raise ApplyError(
            "APIM's built-in master subscription must not become a gateway API key. "
            "Re-run plan and complete prereq:caller-rbac for its callers."
        )
    argv = [
        "az", "aigateway", "api-key", "create", *executor.target.selectors,
        "--gateway-name", executor.target.name, "-n", obj["name"],
    ]
    if obj.get("displayName"):
        argv += ["--display-name", str(obj["displayName"])]
    return argv + ["-o", "json"], []


def _telemetry_exporter_create(
    executor: Executor, step: Step, obj: dict[str, Any]
) -> tuple[list[str], list[str]]:
    """A telemetry exporter on the default workspace.

    The destination is never in APIM -- an `emit-token-metric` policy names
    dimensions, not where they go -- so it comes from the settled decision.
    """
    kind = obj.get("kind")
    if kind not in {"ApplicationInsights", "OpenTelemetry"}:
        raise ApplyError(
            f"{kind!r} is not a telemetry exporter kind; the decision must name "
            "ApplicationInsights or OpenTelemetry and where it sends to."
        )
    settings = obj.get("settings") or {}
    if not settings:
        raise ApplyError(
            "this exporter has no destination. APIM's metric policy names no sink, so the "
            "connection string or OTLP endpoint has to be settled on the item first."
        )
    # What each kind requires, in the service's own words. Checked here because
    # the alternative is a phase that stops on a ValidationError naming fields
    # the operator never saw in the plan.
    if kind == "OpenTelemetry" and not any(
        settings.get(field) for field in _OTLP_ENDPOINTS
    ):
        raise ApplyError(
            "an OpenTelemetry exporter needs at least one of "
            + ", ".join(_OTLP_ENDPOINTS)
            + f"; this one carries {', '.join(sorted(settings)) or 'nothing'}."
        )
    if kind == "ApplicationInsights" and not settings.get("connectionString"):
        raise ApplyError(
            "an Application Insights exporter needs a connectionString; this one carries "
            + (", ".join(sorted(settings)) or "nothing")
        )
    flag = "--application-insights" if kind == "ApplicationInsights" else "--open-telemetry"
    # Through a file: a connection string carries an instrumentation key, and a
    # scalar flag would put it in this machine's process list.
    path = executor._json_file(settings)
    argv = [
        "az", "aigateway", "telemetry-exporter", "create", *executor.target.selectors,
        "--gateway-name", executor.target.name, "-n", obj.get("name") or "appinsights",
        "--kind", kind, flag, f"@{path}",
    ]
    if obj.get("payloadCapture") is not None:
        argv += ["--payload-capture", "true" if obj["payloadCapture"] else "false"]
    return argv + ["-o", "json"], [path]


def _identity_choice(obj: dict[str, Any]) -> list[str]:
    """Which identity this step assigns, honouring a settled reuse decision."""
    decision = str(obj.get("decision") or "")
    if decision.startswith("reuse:"):
        return [decision.split("reuse:", 1)[1]]
    return list(obj.get("userAssigned") or [])


def _identity_desired(executor: Executor, obj: dict[str, Any]) -> dict[str, Any]:
    """What `identity show` should report once this step has run.

    The planned object says what to assign; verification needs what the read
    returns. Comparing the two directly never matched, so the step could not be
    verified however many times it succeeded.
    """
    return {"type": "UserAssigned" if _identity_choice(obj) else "SystemAssigned"}


def _model_desired(executor: Executor, obj: dict[str, Any]) -> dict[str, Any]:
    """A model registration as `model show` returns it.

    The command takes --deployment-config and --provider-name; the read reports
    the first as `deployment` and the second only in the resource path, which
    the reader already selects on. Comparing the sent shape against the
    returned one failed on both for every model, however correctly created.
    """
    return {
        "name": obj["name"],
        "deployment": obj.get("deploymentConfig") or {},
        "supportedEndpoints": obj.get("supportedEndpoints") or [],
        "apiFormat": obj.get("apiFormat"),
    }


def _model_policy_desired(executor: Executor, obj: dict[str, Any]) -> dict[str, Any]:
    """A token limit as `model show` returns it.

    Read from a live gateway after the first write: the policy comes back in the
    model's `policies` array as

        {"count": 10000, "counterKey": ["identity"], "period": "minute",
         "scope": "resource", "type": "tokenLimit"}

    which is a different shape from the one the command took in three ways.
    `count` is a number where the plan carries the source attribute's string,
    `counterKey` is always an array, and `scope` is added by the service. The
    planned object compared straight against that read reported a correctly
    written policy as "exists but does not match the desired state".
    """
    settings = obj.get("settings") or {}
    policy: dict[str, Any] = {
        "type": obj.get("type") or "tokenLimit",
        "period": settings.get("period") or "minute",
    }
    count = settings.get("count")
    if count is not None:
        try:
            policy["count"] = int(str(count))
        except ValueError:
            policy["count"] = count
    dimensions = _counter_dimensions(obj)
    if dimensions:
        policy["counterKey"] = dimensions
    # Not `scope`: the service sets it, so it says nothing about this write.
    return {"policies": [policy]}


def _baseline_desired(executor: Executor, obj: dict[str, Any]) -> Any:
    """A gateway-wide baseline as `policy list` returns it.

    Read from a live gateway after the first write: the array holds

        {"callsPerPeriod": 100000, "counterKey": ["identity"],
         "periodSeconds": 60, "scope": "workspace", "type": "requestRateLimit"}

    so the numbers come back as numbers where the plan holds the source
    attribute's string, and `scope` is the service's. A list, because the read
    is the whole baseline and this step wrote one entry of it.
    """
    kind = obj.get("type")
    settings = obj.get("settings") or {}
    policy: dict[str, Any] = {"type": kind}

    def number(field: str, key: str) -> None:
        value = settings.get(key)
        if value is None:
            return
        try:
            policy[field] = int(str(value))
        except ValueError:
            policy[field] = value

    if kind == "requestRateLimit":
        number("callsPerPeriod", "callsPerPeriod")
        number("periodSeconds", "periodSeconds")
        dimensions = _counter_dimensions(obj)
        if dimensions:
            policy["counterKey"] = dimensions
    elif kind == "ipFilter":
        # Read back as {"action": "deny", "cidrRanges": [...], "scope":
        # "resource"}: the action lowercased, and the ranges under a name the
        # command does not use. Comparing the type alone -- all this could do
        # before one had ever been written -- passed any filter at all, however
        # wrong its addresses.
        policy["action"] = _ip_filter_action(settings.get("action"))
        if settings.get("ranges"):
            policy["cidrRanges"] = [str(entry) for entry in settings["ranges"]]
    else:
        # A gateway-wide token limit has never been written from here.
        return {}
    return [policy]


def _named_object_desired(executor: Executor, obj: dict[str, Any]) -> dict[str, Any]:
    """What a read establishes for an object this tool creates by name.

    The settings are deliberately not compared. A gateway-wide policy and a
    telemetry exporter have read-back shapes nobody here has observed yet, and
    guessing at field names would report a correct write as failed. Existence
    under the name that was asked for is what this does establish; the step
    says `unverified` about the rest rather than claiming it.
    """
    return {"name": obj["name"]} if obj.get("name") else {}


def _alias_desired(executor: Executor, obj: dict[str, Any]) -> dict[str, Any]:
    """An alias as `model-alias show` returns it.

    The read reports `aliasName` for what was sent as --routing-name, and each
    backend model by resourceId, not modelName or providerName. The id is
    what establishes that the alias points at the intended model, so an
    unresolved one is held as a value that cannot match rather than dropped.
    """
    backends = []
    for backend in obj.get("backendModels") or []:
        resource_id = backend.get("resourceId") or executor._model_resource_id(
            backend.get("providerName"), backend.get("modelName")
        )
        backends.append({
            "resourceId": resource_id
            or f"<unresolved model {backend.get('modelName')!r}>",
            "when": backend.get("when"),
        })
    desired: dict[str, Any] = {
        "aliasName": obj["routingName"],
        "supportedEndpoints": obj.get("supportedEndpoints") or [],
    }
    if backends:
        desired["backendModels"] = backends
    return desired


def _alias_name(spec: dict[str, Any]) -> str:
    return spec.get("name") or str(spec["routingName"]).replace("/", "-").replace(".", "-")


_BUILDERS: dict[str, Callable[[Executor, Step, dict[str, Any]], tuple[list[str], list[str]]]] = {
    "gateway.create": _gateway_create,
    "identity.assign": _identity_assign,
    "provider.create": _provider_create,
    "model.create": _model_create,
    "alias.create": _alias_set,
    "mcp.create": _mcp_create,
    "model.policy": _model_policy_set,
    "policy.update": _policy_set,
    "key.create": _api_key_create,
    "telemetry.create": _telemetry_exporter_create,
}

# What this tool can author, as opposed to what it knows a phase for. The
# difference is work a run reports as `by hand`, and the plan says so at
# planning time: `policies` and `keys` hold capabilities the gateway supports
# and the CLI exposes, which nothing here builds yet.
AUTHORED_HERE: frozenset[str] = frozenset(_BUILDERS)

# What each builder's command does with an object that is already there, which
# is what decides whether a re-run may write over one.
#
# A `set` states the whole object and converges by being run again, so for those
# the write *is* the reconcile: refusing it would leave an alias nobody could
# ever repoint or a ceiling nobody could correct.
#
# A `create` is not that. The catalogue says of `model-provider create` that
# "create is not guaranteed create-only", which is the worse of the two
# outcomes: running it again over a provider somebody repaired by hand replaces
# their work with the plan's and reports a clean create. Where the service does
# reject the name instead, the phase stops on a message about the command --
# "The displayName property is required" -- while the object it is about sits in
# the gateway serving traffic. Asked of every builder, because a capability
# added without an answer would take the default that caused this.
_WRITE_KIND: dict[str, str] = {
    "identity.assign": "set",     # identity assign, naming the identity to hold
    "alias.create": "set",        # model-alias set, the one documented create-or-update
    "model.policy": "set",        # model policy set
    "policy.update": "set",       # policy set-rate-limit, set-token-limit, set-ip-filter
    "gateway.create": "create",
    "provider.create": "create",
    "model.create": "create",
    "mcp.create": "create",
    "key.create": "create",
    "telemetry.create": "create",
}

_CREATES: frozenset[str] = frozenset(
    capability_id for capability_id, kind in _WRITE_KIND.items() if kind == "create"
)


def _already_there(capability_id: str, desired: Any, observed: Any, checkable: bool, note: str
                   ) -> tuple[str, str, list[str]] | None:
    """What a read that found the object settles, or None to go on and write.

    Three answers, and the middle one is what a re-run turns on. An object that
    matches the plan needs no write: that is how a phase resumes, and it is the
    answer a `key.create` and a `model.create` have been giving all along. An
    object that is there and *different* is a question for a person -- silently
    overwriting it loses whatever they did to it, and silently passing claims a
    configuration nothing established -- so it is named, with the fields that
    diverge, and left alone. Absent is the ordinary case and answers None.
    """
    if checkable and _matches(desired, observed):
        return "verified", "already present with the desired state" + note, []
    if capability_id not in _CREATES:
        # A setter reconciles by being run again, so a divergence is not a
        # conflict here -- it is the write this step exists to perform.
        return None
    if not checkable:
        # Present under the name the plan asked for, and the plan constrains
        # nothing a read can carry, so there is no comparison to make and no
        # claim to stake on one. Creating it a second time is the one answer
        # that would be wrong.
        return ("unverified",
                "already present, and nothing in it could be compared against the plan; it was "
                "not created again" + note, [])
    return ("conflict", _mismatch(
        desired, observed,
        "an object of that name is already there and is not the one the plan asks for; nothing "
        "was overwritten"), [])


# Where the object a step plans and the object its read returns are different
# shapes, this translates one into the other for verification.
_DESIRED: dict[str, Callable[[Executor, dict[str, Any]], dict[str, Any]]] = {
    "identity.assign": _identity_desired,
    "model.create": _model_desired,
    "alias.create": _alias_desired,
    "model.policy": _model_policy_desired,
    "key.create": _named_object_desired,
    "telemetry.create": _named_object_desired,
    "policy.update": _baseline_desired,
}

# Fields the control plane accepts on write and never returns on read. They are
# dropped before comparison for the same reason a credential is: the read cannot
# carry them, so comparing can only fail, and a correctly created object would
# be reported as not matching its plan.
#
# `model show` on a live gateway returns deployment, displayName, endpoints,
# providerKind and supportedEndpoints -- apiFormat is accepted by `model create`
# and absent from every read.
_NOT_RETURNED: dict[str, tuple[str, ...]] = {
    "model.create": ("apiFormat",),
}

# Options the catalogue marks required, checked before a command is run.
_REQUIRED_FLAGS = {
    "model.create": ["deployment-config", "api-format", "supported-endpoints"],
    "provider.create": ["kind"],
    "alias.create": ["routing-name", "backend-model"],
    "mcp.create": ["endpoints"],
    "gateway.create": ["location"],
}

_READERS: dict[str, Callable[[Executor, Step, dict[str, Any]], list[str]]] = {
    "gateway.create": lambda e, s, o: ["az", "aigateway", "show", *e.target.selectors,
                                     "-n", e.target.name, "-o", "json"],
    "provider.create": lambda e, s, o: ["az", "aigateway", "model-provider", "show", *e.target.selectors,
                                      "--gateway-name", e.target.name, "-n", o["name"],
                                      "-o", "json"],
    "model.create": lambda e, s, o: ["az", "aigateway", "model", "show", *e.target.selectors,
                                   "--gateway-name", e.target.name,
                                   "--provider-name", o.get("providerName", ""),
                                   "-n", o["name"], "-o", "json"],
    "alias.create": lambda e, s, o: ["az", "aigateway", "model-alias", "show", *e.target.selectors,
                                   "--gateway-name", e.target.name, "-n", _alias_name(o),
                                   "-o", "json"],
    "identity.assign": lambda e, s, o: ["az", "aigateway", "identity", "show", *e.target.selectors,
                                        "-n", e.target.name, "-o", "json"],
    "mcp.create": lambda e, s, o: ["az", "aigateway", "mcp", "show", *e.target.selectors,
                                 "--gateway-name", e.target.name, "-n", o["name"],
                                 "-o", "json"],
    # A model policy reads back on the model it was set on.
    "model.policy": lambda e, s, o: ["az", "aigateway", "model", "show", *e.target.selectors,
                                     "--gateway-name", e.target.name,
                                     "--provider-name", o.get("providerName", ""),
                                     "-n", o.get("modelName", ""), "-o", "json"],
    "policy.update": lambda e, s, o: ["az", "aigateway", "policy", "list", *e.target.selectors,
                                      "--gateway-name", e.target.name, "-o", "json"],
    "key.create": lambda e, s, o: ["az", "aigateway", "api-key", "show", *e.target.selectors,
                                   "--gateway-name", e.target.name, "-n", o["name"], "-o", "json"],
    "telemetry.create": lambda e, s, o: [
        "az", "aigateway", "telemetry-exporter", "show", *e.target.selectors,
        "--gateway-name", e.target.name, "-n", o.get("name") or "appinsights", "-o", "json",
    ],
}


# ------------------------------------------------------------------- helpers


def _run(argv: list[str], _payload: dict[str, Any] | None = None) -> CommandResult:
    # Resolved at the call, not in the journal: the journal records the command an
    # operator would re-run, which is `az`, not this machine's path to it.
    try:
        proc = subprocess.run(az_argv(argv), capture_output=True, text=True, timeout=600)
    except FileNotFoundError:
        return CommandResult(127, "", CLI_MISSING)
    except subprocess.TimeoutExpired:
        # Unestablished, not failed: the service may have accepted the write.
        return CommandResult(124, "", "the command timed out before reporting an outcome")
    return CommandResult(proc.returncode, proc.stdout, proc.stderr)


def _object_label(obj: dict[str, Any]) -> str:
    """How to refer to one object of a step, in the words the plan used."""
    for key in ("modelName", "name", "aliasName", "routingName"):
        if obj.get(key):
            return str(obj[key])
    if obj.get("type"):
        return str(obj["type"])
    return ""


def _objects_digest(objects: list[dict[str, Any]]) -> str:
    """What a step was verified against, so a later plan change re-checks it."""
    canonical = json.dumps(objects, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def _redact(argv: list[str], files: list[str]) -> list[str]:
    """Record what was run without recording what it carried.

    A file argument is one the build just wrote, which the builder returns
    beside the argv. It used to be one *shaped like* a path -- `@/...` -- and
    that is a different question with the same answer only on POSIX:
    `tempfile.mkstemp` returns `C:\\Users\\...\\tmpX.json` on Windows, so the
    argument reads `@C:\\...`, the test never matched, and the path went
    through unredacted into the journal and into every rehearsed command the
    operator reviews. A check that silently matches nothing looks exactly like
    one that found nothing to do, which is the failure this codebase names
    everywhere else.

    Asking what the build wrote also cannot over-reach. Matching on the shape
    would redact any argument that happened to start with `@`; these are the
    paths this run created, and nothing else can collide with them.
    """
    written = {f"@{path}" for path in files}
    return ["@<tempfile>" if part in written else part for part in argv]


# Payload fields whose value is a credential whatever it looks like. The plan's
# own shape for a credential is a `$secretRef`, which `write_only` answers for;
# this answers for one an operator writes straight into a decision, which the
# telemetry item asks them to -- its `needsFact` names `connectionString`, and
# an Application Insights connection string carries an instrumentation key. No
# heuristic over the value finds that one: `InstrumentationKey=<guid>` matches
# none of the key shapes in `secretrefs`, and the value a heuristic misses is the
# value this would print.
_CREDENTIAL_FIELDS = frozenset({"connectionstring"})


def _shown_payload(value: Any, key: str | None = None) -> Any:
    """A copy of a payload that can be printed beside the command carrying it.

    Three guards, because each sees a credential the others cannot. A
    `$secretRef` -- `write_only`, the notion the read-back comparator already
    uses for a field no read returns -- becomes the reference id, which says
    *which* credential is wired in without saying what it is, and that is the
    reviewable half. A field in `_CREDENTIAL_FIELDS` is one no heuristic can
    judge. Every other string goes to the collector's own literal detector, so
    a credential some later builder puts in a payload is withheld by the rule
    that already keeps one out of the inventory.

    What makes this safe is where it is called from rather than what it
    matches: `_json_file` hands it the builder's payload, upstream of
    `_resolve_secrets`. A resolved credential exists only on an `--execute`
    run, only between that call and the 0600 file it is written to, and is not
    reachable from here.
    """
    if write_only(value):
        ref = value.get("$secretRef") if isinstance(value, dict) else None
        return f"<{ref}, resolved at apply time>" if ref else value
    if isinstance(value, dict):
        return {name: _shown_payload(item, name) for name, item in value.items()}
    if isinstance(value, list):
        # The key travels with the list, because a credential in one is named
        # by the field holding it and not by its index.
        return [_shown_payload(item, key) for item in value]
    if isinstance(value, str) and (
        (key or "").lower() in _CREDENTIAL_FIELDS
        or secretrefs.classify_literal(value, parameter_name=key)
    ):
        return secretrefs.redact(value)
    return value


# Every marker `_resolve_secrets` answers for, and what each stands for in the
# words a step's detail says it in. One list, because "which markers are
# resolvable" and "which fields a read cannot confirm" are the same question
# asked twice -- and a step has to name which field went unverified, since
# "write-only" of a credential and of an inline contract are the same fact
# about the read and two different things to have taken on trust.
RESOLVED_MARKERS = {"$secretRef": "credential", OPENAPI_MARKER: "OpenAPI contract"}


def _write_only_subjects(value: Any) -> list[str]:
    """What in this object a read can never confirm, named."""
    return [
        subject for marker, subject in RESOLVED_MARKERS.items()
        if _holds_marker(value, marker)
    ]


def _holds_marker(value: Any, marker: str) -> bool:
    if isinstance(value, dict):
        return set(value) == {marker} or any(_holds_marker(item, marker) for item in value.values())
    if isinstance(value, list):
        return any(_holds_marker(item, marker) for item in value)
    return False


def _refuse_placeholders(payload: dict[str, Any]) -> None:
    """Stop a value this tool meant to fill in from being sent as its marker.

    A `$`-prefixed key is this tool's own notation for "resolved later", and
    the resolvers above are all there are. One still present when the payload
    is being written out is a value nothing supplied, and sending it puts the
    literal marker into the gateway: `specSource: {"type": "url",
    "$fromExport": "orders-rest"}` is the one that shipped, on every tool server
    projected from a REST API, and it would have failed its write with an
    opaque service error after the operator had already approved the phase.

    That marker is still refused and the one beside it resolved, which is the
    distinction worth keeping: `$fromExport` names an API, and an API name is
    not an export -- a plan written by a release that carried it has no ARM
    read in it for this one to run. So an old plan fails closed rather than
    half-resolving, and so does a hand-edited one, in a rehearsal as well as an
    execution.
    """
    unresolved = sorted(key for key in payload if key.startswith("$"))
    if unresolved:
        raise ApplyError(
            f"the plan leaves {', '.join(unresolved)} unresolved in {json.dumps(payload)[:200]}. "
            "A `$`-prefixed key is a value this tool was to supply and did not, and sending it "
            "would write the placeholder itself into the gateway. Re-run plan against a current "
            "inventory, and see the plannerGap on the item that carries this object."
        )


def _read_path(body: Any, path: str) -> Any:
    """Follow a recorded `$.a.b` path into a response body.

    Deliberately the narrow thing the recipes need and not a JSONPath: every
    `valuePath` this tool writes is a chain of object keys. Anything richer
    would be a second query language to keep agreeing with the collector, and
    the point of honouring the recorded path is that there is only one place
    the answer's location is stated.
    """
    current = body
    for key in str(path or "").lstrip("$").strip(".").split("."):
        if not key:
            continue
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _top_level_keys(body: Any) -> str:
    """What the response did carry, for an error that would otherwise guess."""
    if isinstance(body, dict) and body:
        return "keys " + ", ".join(sorted(repr(k) for k in body))
    return "no object body"


def _refuse_foreign_arm_url(url: str, endpoint: str, api: str) -> None:
    """Keep the operator's management token on the management plane.

    The export URL is read out of the plan, which is a file an operator edits
    and a reviewer approves, so it is an input and not a constant. `ArmClient`
    attaches a bearer token to whatever it is given; one pointed at another
    host would hand that token over, from a step the operator had already
    approved for a different reason. Checked by origin -- scheme and host of
    the endpoint this client authenticates to -- because that is the whole
    claim being made.
    """
    want, got = urllib.parse.urlsplit(endpoint), urllib.parse.urlsplit(url)
    if (got.scheme, got.netloc) != (want.scheme, want.netloc):
        raise ApplyError(
            f"the plan asks for the OpenAPI contract of {api} from {got.netloc or url!r}, which "
            f"is not {want.netloc}. This read carries your Azure management token, so it is sent "
            "to Azure Resource Manager and nowhere else. Re-plan from a current inventory."
        )


def _openapi_document(body: bytes, api: str) -> dict[str, Any]:
    """What the export link returned, if it is a contract the target can take.

    Three things are checked and no more. It has to parse as JSON, because the
    export was asked for as `openapi+json-link` and the gateway is handed JSON;
    it has to declare `openapi`, since a `swagger: "2.0"` document is a
    different language and means something other than what was asked for
    answered; and `servers[].url` has to be an absolute http(s) address,
    because that is where the gateway will call the tools and a relative one
    would have it calling itself.

    Nothing is rewritten. A document whose server URL this tool filled in would
    be a guess at which host the operator wants the tools served from -- APIM's
    gateway, which keeps the REST API's policies, or the backend behind it,
    which does not -- and that is a migration decision, not a defect to patch
    over silently.
    """
    try:
        document = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise arm_mod.DocumentError(
            "the exported definition is not the JSON document the export was asked for "
            f"(`openapi+json-link`): {exc}"
        ) from exc
    if not isinstance(document, dict) or not document.get("openapi"):
        version = document.get("swagger") if isinstance(document, dict) else None
        raise arm_mod.DocumentError(
            f"the exported definition of {api} declares no `openapi` version"
            + (f" -- it is Swagger {version}" if version else "")
            + ", and a tool-server source takes an OpenAPI 3 document."
        )
    servers = document.get("servers") or []
    absolute = [
        server.get("url") for server in servers
        if isinstance(server, dict) and str(server.get("url") or "").startswith(("http://", "https://"))
    ]
    if not absolute:
        raise arm_mod.DocumentError(
            f"the exported definition of {api} names no absolute `servers[].url`, so the "
            "gateway would have no address to call its tools at. Set the API's server URL in "
            "APIM, or register this tool server by hand against the host you want called."
        )
    return document


def write_only(value: Any) -> bool:
    """A field the control plane accepts but never returns.

    A credential is the obvious case: the API takes `apiKey.value` on write and
    omits it on every read, by design. Comparing it against a read-back can only
    ever fail, so a correctly configured provider reported as mismatched.

    An inline OpenAPI contract is the other: the service stores the tools it
    derived from the document, not the document, and `mcp update` is documented
    as merging a `contentBase64` that is left out the way it merges a stored
    secret. So the plan holds a marker, the read holds neither, and comparing
    them would fail every tool server this tool ever builds from a REST API.
    """
    if isinstance(value, dict) and len(value) == 1 and next(iter(value)) in RESOLVED_MARKERS:
        return True
    return value in ("<resolved at apply time>", EXPORTED_AT_APPLY_TIME)


def _comparable(desired: Any) -> bool:
    """Whether this desired shape actually constrains anything.

    `_subset` answers "is every wanted field present with that value", so a
    shape with no wanted fields is satisfied by any object at all. Letting that
    count as verification would pass a step that checked nothing, which is the
    one thing a read-back exists to rule out.
    """
    if write_only(desired):
        return False
    if isinstance(desired, dict):
        return any(_comparable(value) for value in desired.values())
    if isinstance(desired, list):
        return any(_comparable(value) for value in desired)
    return desired is not None


# What a write is translated into on its way to the control plane. `az
# aigateway` takes one shape on its flags and stores another -- 1.0.0b34 does
# this in `_wire.py` -- so a read returns the object under different names from
# the ones the plan sent it under, and comparing the two directly reported a
# correct object as not matching its plan. A tool server created from this
# tool's own plan read back with `mode: "failClosed"` for the `required: true`
# it was given and its address at `mcp.endpoint.url` rather than `mcp.url`, and
# the step failed on a server that was answering `tools/list` at the time.
#
# Both sides are rewritten, not the plan alone, because which spelling a read
# uses depends on the installed extension: the catalogue pins 1.0.0b31, whose
# reads are flat, and b34 stores the nested shape. Translating the plan into one
# release's names would fix that release and break the other.
#
# Merging two spellings of one configuration is not the same as dropping a field
# from the comparison. Every rewrite below is a renaming the CLI itself
# performs, and the values survive it: a read saying `failOpen` where
# `failClosed` was planned still differs, and still fails.
_FAILURE_MODE = {True: "failClosed", False: "failOpen"}

# The periods a rate limit is counted over, as both halves name them.
_PERIOD_SECONDS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}


def _canonical(value: Any) -> Any:
    """One object under one set of names, whichever of the two it arrives in."""
    if isinstance(value, list):
        return [_canonical(item) for item in value]
    if not isinstance(value, dict):
        return value
    out: dict[str, Any] = {key: _canonical(item) for key, item in value.items()}

    for backend in out.get("backendModels") or []:
        if isinstance(backend, dict):
            when = backend.get("when")
            if isinstance(when, str):
                when = when.strip()
                if when and not when.startswith("@cel("):
                    when = f"@cel({when})"
            backend["when"] = when

    # A tool-server source's failure mode. `--endpoints` takes `required` and
    # the service stores `mode`, and the difference the field makes is whether a
    # backend that is down shortens the tool list or fails the discovery call.
    if isinstance(out.get("required"), bool):
        required = out.pop("required")
        out.setdefault("mode", _FAILURE_MODE[required])

    # An address, which the stored shape wraps in an object of its own and
    # reaches through a field named after the thing rather than the URL: a
    # provider's `endpoint: "https://..."` is stored as `endpoint: {"url":
    # "https://..."}`, and an MCP source's `mcp.url` as `mcp.endpoint.url`.
    endpoint = out.get("endpoint")
    if "url" not in out:
        if isinstance(endpoint, str):
            out["url"] = out.pop("endpoint")
        elif isinstance(endpoint, dict) and isinstance(endpoint.get("url"), str):
            out["url"] = out.pop("endpoint")["url"]

    # The provider kind, under the name `--kind` gives it. One-directional: the
    # stored name belongs to a provider and to nothing else, where `kind` is
    # also what a tool-server source and a credential call their discriminator.
    if "modelProviderType" in out and "kind" not in out:
        out["kind"] = out.pop("modelProviderType")

    # A gateway-wide rate limit, which is set in calls and seconds and stored in
    # the word the service counts by. Only on the policy whose type says so: a
    # token limit's `count` is a token ceiling, and renaming that one would
    # compare a model's quota against a call rate and call them equal.
    if out.get("type") == "requestRateLimit":
        if "count" in out and "callsPerPeriod" not in out:
            out["callsPerPeriod"] = out.pop("count")
        seconds = _PERIOD_SECONDS.get(str(out.get("period") or "").strip().lower())
        if seconds is not None and "periodSeconds" not in out:
            out["periodSeconds"] = seconds
            out.pop("period")

    # A provider's credential, which is written inside the section it
    # authenticates and stored beside it.
    for section in ("foundry", "custom"):
        nested = out.get(section)
        if isinstance(nested, dict) and "authentication" in nested and "authentication" not in out:
            out["authentication"] = nested.pop("authentication")
    if isinstance(out.get("authentication"), dict):
        out["authentication"] = _canonical_credential(out["authentication"])
    return out


def _canonical_credential(auth: dict[str, Any]) -> dict[str, Any]:
    """One credential, under the names the stored object uses.

    `kind` is the flag's discriminator and the stored credential carries none:
    an api key is held as the request header it becomes, and a managed identity
    as the audience it asks for. The secret itself is left as it was found --
    the plan holds a reference and a read holds a redaction, and `_subset` is
    what declines to compare the two.
    """
    kind = str(auth.get("kind") or "").strip().lower()
    if kind == "apikey":
        key = auth.get("apiKey") or {}
        header: dict[str, Any] = {"name": key.get("headerName") or "api-key"}
        if key.get("value") is not None:
            header["value"] = key["value"]
        return {"headers": [header]}
    if kind == "managedidentity":
        return {"managedIdentity": auth.get("managedIdentity") or {}}
    return {key: item for key, item in auth.items() if key != "kind"}


def _matches(desired: Any, observed: Any) -> bool:
    """Whether a read-back satisfies the plan, in either release's spelling."""
    return _subset(_canonical(desired), _canonical(observed))


def _mismatch(desired: Any, observed: Any,
              said: str = "the object exists but does not match the desired state") -> str:
    """Why a read did not satisfy the plan, for a step that has to say so.

    The lead sentence is the caller's because the same divergence means two
    different things: after a write it is a write that did not take, and before
    one it is an object somebody else configured. The fields it names are the
    same either way.
    """
    diverged = _divergences(_canonical(desired), _canonical(observed))
    return f"{said}: {'; '.join(diverged[:3])}" if diverged else said


def _shown(value: Any) -> str:
    """One value, short enough to sit in a step's detail beside two others."""
    text = json.dumps(value, sort_keys=True, default=str)
    return text if len(text) <= 60 else text[:57] + "..."


def _divergences(desired: Any, observed: Any, path: str = "") -> list[str]:
    """Which fields a read-back did not satisfy, named.

    "the object exists but does not match the desired state" is equally true of
    a renamed field and of an upstream pointing somewhere else, and an operator
    reading it off a stopped phase has two shapes to diff by hand and nothing
    saying which of them the tool objected to. Fields are named as `_canonical`
    leaves them, which is the one name the comparison knows a field by when the
    plan and the read spell it differently.
    """
    if write_only(desired) or _subset(desired, observed):
        return []
    where = path or "the object"
    if isinstance(desired, dict):
        if not isinstance(observed, dict):
            return [f"{where}: the read holds {_shown(observed)} where an object was planned"]
        lowered = {str(key).lower(): item for key, item in observed.items()}
        properties = lowered.get("properties")
        if isinstance(properties, dict):
            # The same fallback `_subset` makes, in the same order: a field the
            # read puts at the top level outranks one under `properties`.
            lowered = {**{str(k).lower(): v for k, v in properties.items()}, **lowered}
        found: list[str] = []
        for key, value in desired.items():
            if write_only(value):
                continue
            here = f"{path}.{key}" if path else str(key)
            if str(key).lower() in lowered:
                found += _divergences(value, lowered[str(key).lower()], here)
            else:
                found.append(f"{here}: planned {_shown(value)}, absent from the read")
        return found
    if isinstance(desired, list):
        if not isinstance(observed, list):
            return [f"{where}: the read holds {_shown(observed)} where a list was planned"]
        remaining = list(observed)
        found = []
        for index, want in enumerate(desired):
            if write_only(want):
                continue
            here = f"{path}[{index}]"
            matched = next((i for i, got in enumerate(remaining) if _subset(want, got)), None)
            if matched is not None:
                remaining.pop(matched)
            elif not remaining:
                found.append(f"{here}: planned {_shown(want)}, and the read holds none")
            else:
                # The nearest element is the one worth diffing. A source that
                # read back with one field wrong is a near miss, and saying no
                # element matched would send the operator looking for a missing
                # one instead of at the field that moved.
                scores = [len(_divergences(want, got, here)) for got in remaining]
                found += _divergences(want, remaining.pop(scores.index(min(scores))), here)
        return found
    return [f"{where}: planned {_shown(desired)}, read {_shown(observed)}"]


def _subset(desired: Any, observed: Any) -> bool:
    """Whether every field asked for is present with that value.

    Write-only fields are skipped rather than compared: verification establishes
    what can be read, and a secret is deliberately not among it.
    """
    if write_only(desired):
        return True
    if isinstance(desired, dict):
        if not isinstance(observed, dict):
            return False
        lowered = {str(k).lower(): v for k, v in observed.items()}
        properties = lowered.get("properties")
        for key, value in desired.items():
            key_l = str(key).lower()
            if write_only(value):
                # Absent from the read because the API never returns it, which is
                # not the same as missing. Checking for its key would fail every
                # correctly configured credential.
                continue
            if key_l in lowered:
                # Unlike ARM names, CEL literals and identifiers are case-sensitive.
                if key_l == "when":
                    if value != lowered[key_l]:
                        return False
                    continue
                if not _subset(value, lowered[key_l]):
                    return False
            elif isinstance(properties, dict) and key_l in {str(k).lower() for k in properties}:
                match = next(v for k, v in properties.items() if str(k).lower() == key_l)
                if not _subset(value, match):
                    return False
            else:
                return False
        return True
    if isinstance(desired, list):
        # Every wanted element must be satisfied by a distinct observed one.
        # Comparing lengths made this a check in name only: an alias pointing at
        # a completely different model verified cleanly.
        if not isinstance(observed, list):
            return False
        remaining = list(observed)
        for want in desired:
            if write_only(want):
                continue
            for index, got in enumerate(remaining):
                if _subset(want, got):
                    remaining.pop(index)
                    break
            else:
                return False
        return True
    if isinstance(desired, str) and isinstance(observed, str):
        return desired.lower() == observed.lower()
    return desired == observed
