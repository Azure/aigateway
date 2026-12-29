"""Propose a migration plan, and preserve it across regeneration.

The plan is the one living artifact: proposed by the tool, adapted in place by
the agent and the user, then executed. Every item arrives with a recommended
value and the reasoning behind it -- ``needs-decision`` means "confirm or change
this", not "the tool has no opinion".

Regeneration is safe. An adapted item is preserved, and re-opened only when the
APIM facts *it* was decided against actually changed. An unrelated change never
disturbs settled work.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import ipaddress
import json
from typing import Any, Callable

from . import ids
from . import policy as policy_mod
from .capability import CapabilityError, CapabilityMap
from .detect import MCP_PATTERNS, PROJECTED_CONTRACTS, dialect_target, projected_contracts
from . import dispatch
from .dispatch import selector

SCHEMA_VERSION = "1.0"
GENERATOR_VERSION = "0.1.0"
KEY_ACCESS_PREREQUISITE = "prereq:key-based-access"

# Every place the planner chooses a rule, declared where the choosing happens.
# `migrate_apim.compile` reads these to decide whether a rule in rules.json can
# ever be selected; see migrate_apim/dispatch.py for why they are not a separate
# list somewhere else.
MCP_BY_PATTERN = selector(
    "assets",
    selects="apim.apis[]",
    # `projectedContracts` separates the two tool-projection outcomes, and only
    # those: it is null for every other pattern, so a rule pinning it says
    # nothing about a passthrough or a router. What it decides is whether the
    # server has a target at all -- a projection registers as its source APIs'
    # OpenAPI contract, and a contract APIM will not export is not a thinner
    # migration but no migration.
    keys=("type", "pattern", "projectedContracts"),
    # `type` needs a vocabulary of its own. Without it this site governs the
    # agent rule as well -- `{type}` is a subset of `{type, pattern}` -- so two
    # sites claimed one rule, and `rule-field-unread` asked the wrong one what
    # it reads.
    values={"type": ("mcp",), "pattern": MCP_PATTERNS,
            "projectedContracts": PROJECTED_CONTRACTS},
    site="plan._mcp",
    reads=("verdict", "answer", "capabilityId", "proposal", "rationale", "options"),
)
# The tool list is its own object on the server, and both questions about it are
# asked of that object. `where: {toolDiscovery: "runtimeOnly"}` claimed to read
# `assets.mcpServers[].toolDiscovery`, which is a record and never equal to a
# string; what it compares is the `status` inside it.
MCP_BY_TOOL_DISCOVERY = selector(
    "assets",
    selects="apim.apis[]",
    keys=("type", "toolDiscovery"),
    values={"type": ("mcp",), "toolDiscovery": ("runtimeOnly", "complete")},
    site="plan._mcp tool exposure",
    reads=("verdict", "answer", "proposal", "rationale", "options"),
)
AGENT_RULE = selector(
    "assets", selects="apim.apis[]", keys=("type",), values={"type": ("a2a",)},
    site="plan._agent",
    reads=("verdict", "answer", "proposal", "rationale", "options"),
)

# The decisions that used to be written here rather than in the file. Each names
# the object it judges by where that object lives, and `where` narrows which
# answer applies. One API raises six questions, and they are six paths rather
# than six invented labels: `ARCHITECTURE.md` has described `assets[]` as
# covering models and modelProviders since before any of it existed -- the rules
# it named (`modelsStatus`, `surfaceStatus`) appeared nowhere but the suite's
# example of a rule nothing selects.
#
# Each declares only the fields its own branch takes off the rule. A shared list
# would have excused the ones it does not: `options` on a rule whose site writes
# its own, `rationale` on one whose sentence is always composed from the asset.
# Both were there, and `rule-field-unread` could not see either.
# Upstream credentials a Custom provider has no field for. The authentication
# enum is ApiKey only in this baseline -- a parameter on the request -- so a
# credential that is anything else has nowhere to go. The provider-auth rule
# below raises a gap for exactly these, and `_custom_auth` emits nothing for
# them: one claim, stated once, so the object and the verdict cannot disagree.
INEXPRESSIBLE_PROVIDER_AUTH = ("basic", "clientCertificate", "credentialManager")
# `Authorization: <scheme> <parameter>`, from a backend's
# `credentials.authorization`. Apart from the three above because the target
# *does* have a shape for it -- ApiKey takes any header name, and `Authorization`
# is a header -- and the obstacle is the value rather than the field: what the
# gateway must send is the scheme joined to the secret, and `apply` substitutes a
# `$secretRef` verbatim, so nothing can prepend `Bearer ` without reading the
# secret. Registering it as read gave the key the hardcoded `api-key` name and
# dropped the scheme, which is wrong twice over.
UNCOMPOSABLE_PROVIDER_AUTH = ("authorizationHeader",)
# Nobody established what the upstream credential is. Not a statement about the
# target at all: the source is what could not be read, so the question is what
# to register rather than whether it maps.
UNREAD_PROVIDER_AUTH = ("undetermined",)
# Every mode `_custom_auth` refuses to invent an object for.
UNREGISTRABLE_PROVIDER_AUTH = (
    INEXPRESSIBLE_PROVIDER_AUTH + UNCOMPOSABLE_PROVIDER_AUTH + UNREAD_PROVIDER_AUTH
)
# A credential the source does not have: no credential on the backend and none
# set by the policies examined. Deliberately outside the tuple above, and so
# outside the provider-auth rule's vocabulary, because this is not a gap to
# decide -- an upstream called unauthenticated registers with no authentication,
# and that is the configuration. What it must not do is register a null api key
# under a header name nothing set, which states a credential the source has not
# got. The reading is the collector's; this only stops the plan improving on it.
UNCREDENTIALED_PROVIDER_AUTH = ("none",)

PROVIDER_RULE = selector(
    "assets", selects="assets.modelProviders[]", site="plan._provider",
    reads=("verdict", "answer", "capabilityId"),
)
# The provider's own credential, which decides whether registering it is a
# mapping or a loss. Selected apart from the provider rule above because the
# subject is the auth record, and `mode` is its field: `selects` carries the
# nesting, `where` names the field, so `compile` can check the path.
PROVIDER_AUTH_RULE = selector(
    "assets", selects="assets.modelProviders[].auth", keys=("mode",),
    values={"mode": UNREGISTRABLE_PROVIDER_AUTH},
    site="plan._provider auth",
    reads=("verdict", "answer", "capabilityId", "proposal", "rationale", "options",
           "blocking"),
)
SURFACE_BY_STATUS = selector(
    "assets", selects="apim.apis[].operations[]", keys=("group",),
    values={"group": ("wildcard",)},
    site="plan._model surface",
    reads=("verdict", "answer", "capabilityId", "proposal", "rationale", "options", "blocking"),
)
# `anyPublishable` is the API's, not the operation's: whether anything on this
# API both maps to a publishable route and has a model behind it that serves
# that route. It is computed in `_model` from the narrowed surface, so it is
# declared computed here rather than read off a record.
SURFACE_PARTIALLY_PUBLISHABLE = selector(
    "assets", selects="apim.apis[].operations[]", keys=("publishable", "anyPublishable"),
    values={"publishable": (False,), "anyPublishable": (True, False)},
    computed=("anyPublishable",),
    site="plan._model surface partial",
    reads=("verdict", "answer", "capabilityId", "proposal", "options", "blocking"),
)
# Two cases, two sites: the indeterminate one proposes nothing, and one selector
# for both would have excused a `proposal` on it that the planner never reads.
DIALECT_TRANSLATING = selector(
    "assets", selects="apim.apis[]", keys=("translation",),
    values={"translation": ("translating",)},
    site="plan._model dialect translating",
    reads=("verdict", "answer", "capabilityId", "proposal", "rationale", "options", "blocking"),
)
DIALECT_INDETERMINATE = selector(
    "assets", selects="apim.apis[]", keys=("translation",),
    values={"translation": ("indeterminate",)},
    site="plan._model dialect indeterminate",
    reads=("verdict", "answer", "capabilityId", "rationale", "options", "blocking"),
)
SESSION_AFFINITY_RULE = selector(
    "assets", selects="apim.backends[].pool.sessionAffinity", site="plan._pool_affinity",
    reads=("verdict", "answer", "capabilityId", "proposal", "rationale", "options"),
)
CATALOGUE_RULE = selector(
    "assets", selects="apim.apis[]", keys=("catalogueFetched", "discoverySource"),
    values={"catalogueFetched": (True, False),
            "discoverySource": ("armDeployments", "backendLanguageModel",
                                "modelsEndpoint", "awsCli", "gcloudCli", "manual", "unknown")},
    site="plan._enumerate_models",
    reads=("verdict", "answer", "capabilityId", "proposal", "rationale", "options", "blocking"),
)
MODEL_REGISTRATION_RULE = selector(
    # The routes themselves, because `--supported-endpoints` is what `model
    # create` requires: a rule asking whether this model has one is asking the
    # same question the command does. A presence test names no literals, so
    # there is no vocabulary to declare.
    "assets", selects="assets.models[].models.resolved[]", keys=("inferenceRoutes",),
    site="plan._model_registration",
    reads=("verdict", "answer", "capabilityId", "proposal", "rationale", "options", "blocking"),
)
# The API itself, because an alias name is the one thing about it that APIM does
# not hold anywhere: it arrives in the request body, so every model needs one.
ALIAS_NAMES_RULE = selector(
    "assets", selects="apim.apis[]", keys=("role",), values={"role": ("modelApi",)},
    site="plan._alias_naming",
    reads=("verdict", "answer", "capabilityId", "proposal", "rationale", "options"),
)
# `policiesBypassed: true` used to say this, which a reader had to negate: what
# it tested was `policiesApplied is False`, a plain equality on a real field.
TOOL_EXPOSURE_BYPASSED = selector(
    "assets", selects="apim.apis[]", keys=("type", "toolsFromGateway"),
    values={"type": ("mcp",), "toolsFromGateway": (True, False)},
    site="plan._mcp tool exposure bypassed",
    reads=("verdict", "answer", "proposal", "options"),
)

# `_structural` is six branches, not one. They share a key and nothing else:
# each raises a different item and takes a different set of fields off its rule.
# One selector for all six would have to declare the union of what they read,
# which would excuse a field on the workspace rule because the telemetry branch
# happens to read it. So each branch declares its own.
def _structural_selector(path: str, site: str, *, reads: tuple[str, ...]) -> Any:
    return selector(
        "structural", selects=path, site=f"plan._structural {site}", reads=reads,
    )


_DECIDED = ("verdict", "answer", "proposal", "rationale", "options")
STRUCTURAL_WORKSPACE = _structural_selector("apim.workspaces[]", "workspace", reads=_DECIDED)
STRUCTURAL_SUBSCRIPTIONS = _structural_selector(
    "apim.subscriptions", "subscriptions", reads=_DECIDED,
)
# Not built by the helper above, because this branch dispatches on a key:
# which options exist depends on what the source reports to. `reuse-appinsights`
# reuses a resource, and an instance whose only logger is `azureMonitor` with no
# `resourceId` has none to reuse -- offered it anyway, the operator goes looking
# for a component that is not there. The reading is the planner's, since no
# field says it, so it is a `where` key and not a path segment.
STRUCTURAL_TELEMETRY = selector(
    "structural", selects="apim.loggers", keys=("reportsToAppInsights",),
    values={"reportsToAppInsights": (True, False)},
    computed=("reportsToAppInsights",),
    site="plan._structural telemetry",
    reads=(*_DECIDED, "capabilityId", "prerequisiteWhen"),
)
STRUCTURAL_CERTIFICATES = _structural_selector(
    "apim.certificates", "certificates",
    reads=("verdict", "answer", "proposal", "rationale"),
)
STRUCTURAL_CREDENTIAL_PROVIDERS = _structural_selector(
    "apim.authorizationProviders", "authorizationProviders",
    reads=("verdict", "answer", "proposal", "rationale"),
)
IDENTITY_RULE = selector(
    "structural", selects="service.identity", keys=("userAssignedIdentities",),
    site="plan._identity",
    reads=("verdict", "answer", "capabilityId", "proposal", "options"),
)
REACHABILITY_BY_SUBNET = selector(
    "structural", selects="service", keys=("needsSubnet",),
    values={"needsSubnet": (True, False)},
    site="plan._structural backendReachability", reads=(*_DECIDED, "capabilityId"),
)

# Five cases of one object, so this site dispatches on a second key. The gateway
# has no policy composition at all -- no fragments, no includes, no inheritance
# -- so every fragment has the same fate, dissolved into whatever includes it,
# and what varies is only whether the dissolution can keep what the fragment
# meant. The path is `policyFragments[]` because APIM has that resource: naming
# `policies[]` and filtering it to `scope.level == "fragment"` put the narrowing
# in code, where nobody reading the rule could see it.
FRAGMENT_DISPOSITIONS = ("dissolved", "conditional", "splitSection", "unreferenced", "unresolved")
STRUCTURAL_POLICY_FRAGMENTS = selector(
    "structural", selects="apim.policyFragments[]", keys=("disposition",),
    values={"disposition": FRAGMENT_DISPOSITIONS},
    computed=("disposition",),
    site="plan._policy_fragments",
    reads=(*_DECIDED, "blocking", "cannotAccept"),
)

READY = "ready"
NEEDS_DECISION = "needs-decision"
ADAPTED = "adapted"

# The one item that decides where gateway telemetry reports.
_TELEMETRY_ITEM = "item:telemetry/destination"

# How an Application Insights component is told from anything else an APIM
# logger can point at. Matched lowercased: ARM returns the provider namespace
# with whatever casing the resource was created with.
_APPINSIGHTS_COMPONENT = "/providers/microsoft.insights/components/"

# Which `collect` flag turns a deliberate skip back on. Naming the flag is the
# difference between an unknown an operator can resolve and one they can only
# be told about.
_FLAG_FOR_COLLECTION = {"operationPolicies": "operation-policies"}
EXCLUDED = "excluded"
STALE = "stale"
TRANSLATE_TO_CEL = "translate-to-cel"


def digest(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def secret_ref(ref_id: str) -> dict[str, str]:
    """A placeholder resolved at apply time from the inventory's recipe.

    The value never enters the plan; only the reference does.
    """
    return {"$secretRef": ref_id}


class PlanBuilder:
    def __init__(
        self,
        inventory: dict[str, Any],
        capabilities: CapabilityMap,
        *,
        previous: dict[str, Any] | None = None,
        target: str | None = None,
    ) -> None:
        # Where this plan deploys to. Recorded on the plan so a resumed session
        # knows the destination without being told again.
        self.target = target or ((previous or {}).get("target") or {}).get("resourceId")
        self.inventory = inventory
        self.caps = capabilities
        self.previous = previous or {}
        self.items: list[dict[str, Any]] = []
        self.prerequisites: list[dict[str, Any]] = []
        # What became of every policy element walked, one bucket each.
        self.policy_coverage: dict[str, int] = {}
        self.unrecognised_policies: list[dict[str, Any]] = []
        self._graph: policy_mod.PolicyGraph | None = None
        self._policy_index: dict[str, dict[str, Any]] = {}
        # `fragment-id`s the selected assets reach and nothing resolves, and
        # what did resolve, by the route it arrived on.
        self._unresolved_fragments: list[str] = []
        self._unreadable_fragments: list[str] = []
        self._fragment_arrivals: dict[str, list[dict[str, Any]]] = {}
        # A model API names the backend it routes to; the provider asset built
        # from that backend is what knows the protocol it speaks.
        self._provider_by_backend: dict[str, dict[str, Any]] = {
            (provider.get("origin") or {}).get("backendId"): provider
            for provider in (inventory.get("assets") or {}).get("modelProviders") or []
            if (provider.get("origin") or {}).get("backendId")
        }
        # The provider asset records which backend it came from and nothing of
        # what that backend was called for people; the title stayed on the APIM
        # record, which is where a display name has to be read from.
        self._backend_by_id: dict[str, dict[str, Any]] = {
            str(backend.get("id")): backend
            for backend in (inventory.get("apim") or {}).get("backends") or []
            if backend.get("id")
        }
        # Every API APIM has, by the id the assets refer to each other with. A
        # tool-projected MCP server is the one asset that is about an API other
        # than its own: its tools are operations of a REST API that is usually
        # no asset at all, and how many operations that API has is how much
        # wider its exported contract is than the tools APIM projects from it.
        self._api_by_id: dict[str, dict[str, Any]] = {
            str(api.get("apiId")): api
            for api in (inventory.get("apim") or {}).get("apis") or []
            if api.get("apiId")
        }

    def _settled(self, item_id: str) -> dict[str, Any] | None:
        """The decision a previous run settled for this item, as a mapping.

        Generation reads settled decisions, not just the merge step, because
        some of them carry the facts the target objects are built from. A
        `list-models` decision names models that exist nowhere in APIM; reading
        it only at merge time preserved the answer and built nothing from it.
        """
        for prior in self.previous.get("items") or []:
            if prior.get("id") != item_id:
                continue
            if prior.get("status") not in {ADAPTED, STALE}:
                return None
            decision = prior.get("decision")
            if decision is None:
                return None
            return decision if isinstance(decision, dict) else {"value": decision}
        return None

    def _settled_value(self, item_id: str) -> Any:
        """The scalar a previous run settled, for an item answered with one."""
        settled = self._settled(item_id)
        return settled.get("value") if settled else None

    # ------------------------------------------------------------- build

    def build(self) -> dict[str, Any]:
        assets = self.inventory.get("assets") or {}
        self._gateway()
        self._identity()
        for provider in assets.get("modelProviders") or []:
            self._provider(provider)
        for model in assets.get("models") or []:
            self._model(model)
        for server in assets.get("mcpServers") or []:
            self._mcp(server)
        for agent in assets.get("agents") or []:
            self._agent(agent)
        self._policies()
        self._structural()
        self._manual_prerequisites()

        merged, orphaned = self._merge_with_previous(self.items)
        self._apply_cel_routing(merged)
        self._check_buildable(merged)
        self._check_produces(merged)
        self._check_supplied(merged)
        self._note_unmapped(merged)
        self._mark_by_hand(merged)
        # Defects in this tool, not decisions for the operator. They are carried
        # on the plan so that whoever reads it sees work that will not happen,
        # rather than discovering it when a phase produces nothing.
        planner_gaps = [
            {"id": item["id"], "gap": item["plannerGap"]}
            for item in merged if item.get("plannerGap")
        ] + [
            {"id": item["id"], "gap": item["unbuildable"]["note"]}
            for item in merged if item.get("unbuildable")
        ]
        service = self.inventory.get("service") or {}
        return {
            "$schema": "https://github.com/Azure/aigateway/tools/migrate-apim/schemas/plan.schema.json",
            "schemaVersion": SCHEMA_VERSION,
            "kind": "apimMigrationPlan",
            "generator": {"name": "migrate-apim", "version": GENERATOR_VERSION, "command": "plan"},
            "generatedAt": _now(),
            "source": {
                "resourceId": service.get("resourceId"),
                "name": service.get("name"),
                "inventoryCapturedAt": (self.inventory.get("collection") or {}).get("completedAt"),
            },
            "target": {
                "resourceId": self.target,
                "capabilities": self.caps.to_dict(),
                "publishableRoutes": self.caps.publishable_routes(),
            },
            "summary": {
                **_summarize(merged),
                "orphanedDecisions": len(orphaned),
                "plannerGaps": len(planner_gaps),
            },
            "prerequisites": self.prerequisites,
            # What became of every policy element the inventory holds. The
            # dispositions are exclusive and `walked` is their sum, so a reader
            # can check the planner against the inventory instead of trusting
            # that an element which raised no item was one that needed none.
            "policyCoverage": {
                "walked": sum(self.policy_coverage.values()),
                "dispositions": dict(sorted(self.policy_coverage.items())),
                "unrecognised": self.unrecognised_policies,
            },
            "plannerGaps": planner_gaps,
            # Settled decisions whose item no longer exists. Dropping them quietly
            # would lose work across a tool change and re-ask as if never asked.
            "orphanedDecisions": orphaned,
            "items": merged,
        }

    # ------------------------------------------------------------- assets

    def _add(
        self,
        *,
        item_id: str,
        source: dict[str, Any],
        kind: str | None,
        verdict: str,
        rationale: str,
        capability_id: str | None = None,
        proposal: Any = None,
        options: list[dict[str, str]] | None = None,
        evidence: dict[str, Any] | None = None,
        target: dict[str, Any] | None = None,
        blocking: bool = False,
        cannot_accept: bool = False,
    ) -> dict[str, Any]:
        capability = self.caps.capability(capability_id)
        status = READY if verdict in {"native", "handled", "notApplicable"} else NEEDS_DECISION
        if verdict in {"handled", "notApplicable"}:
            status = EXCLUDED
        item: dict[str, Any] = {
            "id": item_id,
            "source": source,
            "status": status,
            "kind": kind,
            "verdict": verdict,
            "capabilityId": capability_id,
            "proposal": proposal,
            "decision": None,
            "rationale": rationale,
            "options": options or [],
            "evidence": evidence or {},
            "target": target or {},
            "blocking": blocking,
            "cannotAccept": cannot_accept,
            "decidedAgainst": None,
        }
        if capability and not capability.usable:
            # The catalog declares it; the installed CLI does not expose it. That
            # is a limit of the local tooling, not of the target, and the item has
            # to say so -- otherwise it reads as a missing target capability and
            # the generic loss options send the reader to fix the wrong thing.
            missing = (
                f" (missing {', '.join(capability.missing_options)})"
                if capability.missing_options else ""
            )
            item["status"] = NEEDS_DECISION
            # Three options are written below, so whatever the rule asked for,
            # this one is answered by picking one of them.
            item["kind"] = "choose"
            item["blocking"] = True
            item["capabilityUnavailable"] = {
                "support": capability.support,
                "missingOptions": capability.missing_options,
            }
            item["rationale"] = (
                f"The installed az extension does not expose `az aigateway "
                f"{' '.join(capability.command)}`{missing}. This is a limit of the local CLI, "
                "not of the target."
                + (f" Mapping: {item['rationale']}" if item["rationale"] else "")
            )
            item["options"] = [
                _opt("upgrade-cli", "Install or upgrade the aigateway extension, then re-plan."),
                _opt("retain-in-apim", "Keep this workload on APIM for now."),
                _opt("block", "Stop until the CLI can perform it."),
            ]
        if capability and capability.limitations:
            item["capabilityLimitations"] = capability.limitations
        if item["status"] == NEEDS_DECISION and not item["options"]:
            # An item that asks for a decision without offering one is useless to
            # whoever has to make it. Fall back to the generic set, and say that
            # the rule was incomplete rather than hiding it.
            item["options"] = _loss_options("gap")
            item["rulesGap"] = (
                "No options are defined for this item; the generic set is offered instead. "
                "The mapping rule should name the real choices."
            )
        self.items.append(item)
        return item

    def _gateway(self) -> None:
        """The target gateway itself, created by apply when it is not there yet.

        Region follows the source unless the operator says otherwise; a gateway in
        a different region to its backends pays for every call.
        """
        if not self.target:
            return
        service = self.inventory.get("service") or {}
        self._add(
            item_id=ids.item("gateway", "create"),
            source={"assetId": None, "assetKind": "gateway", "aspect": "create"},
            kind=None,
            verdict="native",
            capability_id="gateway.create",
            rationale=(
                f"Creates the target gateway in {service.get('location')}, following the source's "
                "region so model and tool traffic does not cross one."
            ),
            evidence={"targetResourceId": self.target, "sourceLocation": service.get("location")},
            target={
                "capability": "gateway.create",
                "objects": [{"name": self.target.rstrip("/").rsplit("/", 1)[-1],
                             "location": service.get("location")}],
            },
        )

    def _identity(self) -> None:
        """Give the gateway an identity when any provider authenticates as one.

        Every Foundry provider is registered with ``authentication.kind:
        ManagedIdentity``, so without this step the gateway would be configured
        to authenticate as a principal that does not exist, and the RBAC
        prerequisite would have nothing to grant to.

        Which identity is a real decision. A user-assigned identity carried over
        from the source already holds its grants on the backend accounts, so
        reusing it turns the RBAC prerequisite into a no-op; a fresh
        system-assigned identity is a new principal that must be granted access
        before any model call succeeds.
        """
        providers = (self.inventory.get("assets") or {}).get("modelProviders") or []
        needed = [p for p in providers if (p.get("auth") or {}).get("mode") == "managedIdentity"]
        if not needed:
            return
        identity = (self.inventory.get("service") or {}).get("identity") or {}
        assigned = identity.get("userAssignedIdentities") or []
        rule = IDENTITY_RULE.decide(
            self.caps.structural_rules(), userAssignedIdentities=assigned
        ) or {}
        # Taking a new principal is the choice that exists either way, so the
        # rule states it; reusing one is an option per identity this source
        # carries, which only the inventory can enumerate.
        options = _options_of(rule)
        for entry in assigned:
            options.append(_opt(
                f"reuse:{entry['resourceId']}",
                "Carries the grants this identity already holds on the backends.",
            ))
        proposal = f"reuse:{assigned[0]['resourceId']}" if assigned else rule.get(
            "proposal", "system-assigned")
        self._add(
            item_id=ids.item("identity", "assign"),
            source={"assetId": None, "assetKind": "identity", "aspect": "gatewayIdentity"},
            kind=rule.get("answer"),
            verdict=rule.get("verdict", "partial" if assigned else "native"),
            capability_id=rule.get("capabilityId", "identity.assign"),
            proposal=proposal,
            rationale=(
                f"{len(needed)} provider(s) authenticate as a managed identity, so the gateway needs "
                "one. " + (
                    "The source uses a user-assigned identity that already holds its backend grants; "
                    "reusing it avoids making them again."
                    if assigned else
                    "The source uses a system-assigned identity, whose principal cannot be carried "
                    "over, so the target gets its own and the backend grants must be made against it."
                )
            ),
            # Nothing is offered without a user-assigned identity to reuse, and
            # that is now the rule for that case saying so rather than a guard
            # here: its verdict is native and it carries no options.
            options=options,
            evidence={
                "sourceIdentity": identity,
                "providers": [p["id"] for p in needed],
                "audiences": sorted({(p.get("auth") or {}).get("identity", {}).get("audience")
                                     for p in needed if (p.get("auth") or {}).get("identity")}),
            },
            target={
                "capability": "identity.assign",
                "objects": [{"systemAssigned": not assigned,
                             "userAssigned": [e["resourceId"] for e in assigned] or None}],
            },
        )

    def _provider_display_name(self, provider: dict[str, Any]) -> str:
        """What this provider is called, for people rather than for the API.

        The service requires one: `model-provider create` without
        `--display-name` is rejected with "The displayName property is
        required", so the only question is what it says, never whether to send
        it.

        The backend's title first, because APIM carries it for no other purpose
        than to be read -- an operator who titled a backend has already said how
        they refer to this upstream. Most backends have none, so the usual
        answer is the backend's own name, which is what the hand-written
        migrated-gateway template titles a provider with and what somebody
        comparing the two services will search APIM for.

        The registration name is the last resort, for a provider that came from
        an API's serviceUrl and so has no backend behind it to be named after.
        It is last because it is a slug: workspace-qualified and
        punctuation-stripped, so a `claude-backend` in the `finance` workspace
        registers as `finance-claude-backend`, and titling it that shows the
        operator a name APIM does not use anywhere.
        """
        origin = provider.get("origin") or {}
        backend = self._backend_by_id.get(str(origin.get("backendId") or "")) or {}
        return (
            str(backend.get("title") or "").strip()
            or str(origin.get("backendName") or "").strip()
            or _slug(provider["id"])
        )

    def _provider(self, provider: dict[str, Any]) -> None:
        kind = provider.get("targetProviderKind") or "Custom"
        auth = provider.get("auth") or {}
        objects: dict[str, Any] = {
            "name": _slug(provider["id"]),
            "displayName": self._provider_display_name(provider),
            "kind": kind,
        }
        if kind == "Foundry":
            azure = provider.get("azure") or {}
            # The account's own base URL, derived where the account was read
            # and recorded beside it. Not `provider["endpoint"]`: that is
            # APIM's backend URL, which ends in `/openai` for an Azure OpenAI
            # backend, and the gateway appends the published route to whatever
            # it is given -- so sending it composes
            # `/openai/openai/v1/chat/completions` and 404s, on a provider
            # that reads back `verified`. The models registered under this
            # provider carry the same derived value, so the plan cannot state
            # the upstream in two places and mean two things.
            endpoint = azure.get("providerEndpoint")
            foundry: dict[str, Any] = {}
            # Omitted rather than filled in from APIM, which would be the same
            # defect wearing a fallback's clothes. The gap below says so.
            if endpoint:
                foundry["endpoint"] = endpoint
            foundry["resourceIds"] = (
                [azure["accountResourceId"]] if azure.get("accountResourceId") else []
            )
            foundry["authentication"] = {
                "kind": "ManagedIdentity",
                "managedIdentity": {"resource": "https://cognitiveservices.azure.com/"},
            }
            objects["foundry"] = foundry
        else:
            # APIM's URL unchanged, and deliberately. A custom upstream has no
            # account standing behind it to be asked where it lives, so the
            # backend's own URL is the only statement of it there is -- and it
            # is the URL APIM itself calls, which is the strongest evidence
            # available that the upstream answers there.
            custom: dict[str, Any] = {"endpoint": provider.get("endpoint")}
            authentication = _custom_auth(auth)
            # Omitted rather than nulled: the registration is genuinely
            # incomplete, and the auth rule below is what says so.
            if authentication is not None:
                custom["authentication"] = authentication
            objects["custom"] = custom
        rule = PROVIDER_RULE.decide(self.caps.asset_rules()) or {}
        # The credential outranks the registration. A provider whose upstream
        # is reached a way `model-provider create` cannot express does not
        # register directly, whatever the shape of the rest of it.
        auth_rule = PROVIDER_AUTH_RULE.decide(
            self.caps.asset_rules(), mode=auth.get("mode")
        ) or {}
        label = provider.get("providerLabel") or provider.get("providerKind")
        # Named after this provider, so the sentence is built here. The rule
        # states the mapping as a note rather than a rationale: a rationale it
        # carried would never reach an item, which is the kind of dead field
        # `reads` exists to expose. The gap sentence is the rule's, because what
        # is lost is the same for every provider it covers.
        if auth_rule.get("rationale"):
            rationale = f"{label} provider: {auth_rule['rationale']}"
            # Which credential could not be read is the collector's to say and
            # differs per provider -- an unresolved fragment names itself, an
            # unrouted backend does not. The rule's sentence is the one that
            # holds without it, so the two are stated in that order.
            if auth.get("note"):
                rationale = f"{rationale} {auth['note']}"
        else:
            rationale = f"{label} provider registers directly."
        item = self._add(
            item_id=ids.item("modelProvider", provider["id"]),
            source={"assetId": provider["id"], "assetKind": "modelProvider", "aspect": "registration"},
            kind=auth_rule.get("answer") or rule.get("answer"),
            verdict=auth_rule.get("verdict") or rule.get("verdict", "native"),
            capability_id=auth_rule.get("capabilityId") or rule.get("capabilityId", "provider.create"),
            proposal=auth_rule.get("proposal"),
            options=_options_of(auth_rule) if auth_rule else [],
            rationale=rationale,
            evidence={"endpoint": provider.get("endpoint"), "authMode": auth.get("mode")},
            target={"capability": "provider.create", "objects": [objects]},
            # An unknown credential blocks: registering a provider nobody
            # established a credential for is the failure this review exists
            # to stop, and it cannot be settled by reading the plan.
            blocking=auth_rule.get("blocking", False),
        )
        if kind == "Foundry" and "endpoint" not in objects["foundry"]:
            # Not a decision for the operator and not a loss to accept: the
            # one source of this value is the Foundry account, and nobody read
            # it -- `collect --no-foundry`, an account in an unscanned
            # subscription, or a read that failed. A plannerGap stops `apply`
            # while the plan can still be fixed, which is the alternative to
            # registering a provider on the only other URL in the record and
            # finding out at the first inference call.
            item["plannerGap"] = (
                f"`{provider['id']}` would register with no endpoint: the Foundry account behind "
                f"{provider.get('endpoint')} was never read, so the base URL the gateway calls it "
                "on is unknown. APIM's backend URL is not that base -- it ends in `/openai`, and "
                "the gateway appends the route to whatever it is given -- so it is not used in "
                "its place. Re-run `collect` with Foundry resolution on, adding "
                "`--foundry-subscription` for an account in another subscription, and plan again."
            )

    def _model(self, model: dict[str, Any]) -> None:
        asset_id = model["id"]
        endpoints = model.get("endpoints") or {}
        surface = endpoints.get("surface") or {}
        models = model.get("models") or {}
        self._pool_affinity(model)

        # Scope: how much of what this API publishes can move at all.
        if surface.get("status") == "unbounded":
            rule = SURFACE_BY_STATUS.decide(self.caps.asset_rules(), group="wildcard") or {}
            self._add(
                item_id=ids.item(asset_id, "surface"),
                source={"assetId": asset_id, "assetKind": "modelApi", "aspect": "publishedSurface"},
                kind=rule.get("answer", "choose"),
                verdict=rule.get("verdict", "partial"),
                capability_id=rule.get("capabilityId"),
                proposal=rule.get("proposal"),
                # The collector's note says which wildcards made it unreadable;
                # the rule's sentence is the one that holds without them.
                rationale=surface.get("note") or rule.get("rationale", ""),
                options=_options_of(rule),
                evidence={"surface": surface},
                blocking=rule.get("blocking", True),
            )
        else:
            # What the target publishes, narrowed to what the models behind this
            # API actually serve. Both readings have to hold for an operation to
            # move, and the operator is owed the count that survives both.
            surface = _surface_against_models(surface, _served_routes(models))
            if surface.get("unpublishableCount"):
                rule = SURFACE_PARTIALLY_PUBLISHABLE.decide(
                    self.caps.asset_rules(), publishable=False,
                    anyPublishable=bool(surface.get("publishableCount")),
                ) or {}
                self._add(
                    item_id=ids.item(asset_id, "surface"),
                    source={"assetId": asset_id, "assetKind": "modelApi",
                            "aspect": "publishedSurface"},
                    kind=rule.get("answer", "choose"),
                    verdict=rule.get("verdict", "partial"),
                    capability_id=rule.get("capabilityId"),
                    proposal=rule.get("proposal"),
                    rationale=(
                        f"{surface['publishableCount']} of {surface['operationCount']} "
                        f"operations move. {_left_behind_reasons(surface)}"
                    ),
                    # What `split` costs is this API's number of left-behind
                    # operations, so that one sentence is built here.
                    options=_options_of(rule, {
                        "split": (f"Inference moves; {surface['unpublishableCount']} "
                                  "operations stay on APIM."),
                    }),
                    evidence={"surface": surface},
                    blocking=rule.get("blocking", True),
                )

        # Models: a registration needs a model name.
        if models.get("status") in {"unresolved", "empty", "catalogued"}:
            registrations = self._enumerate_models(model, models)
        else:
            registrations = models.get("resolved") or []
        for resolved in registrations:
            self._model_registration(model, resolved)
        # An alias resolves to a registered model, so a model that is not being
        # registered cannot have one. Aliasing every resolved model regardless
        # published `Decision-1` as a callable name whose target the plan had
        # just settled as an accepted loss -- the aliases phase would look up a
        # model id the models phase never created. Which models have a route is
        # the same question `_model_registration` asked; the answer is reused
        # rather than asked again.
        aliasable = [entry for entry in registrations if entry.get("inferenceRoutes")]
        if aliasable:
            self._alias_naming(model, aliasable)

        # Dialect translation.
        translation = endpoints.get("translation") or {}
        if translation.get("status") == "translating":
            rule = DIALECT_TRANSLATING.decide(self.caps.asset_rules(), translation="translating") or {}
            self._add(
                item_id=ids.item(asset_id, "dialect"),
                source={"assetId": asset_id, "assetKind": "modelApi", "aspect": "callerDialect"},
                kind=rule.get("answer", "choose"),
                verdict=rule.get("verdict", "partial"),
                capability_id=rule.get("capabilityId"),
                proposal=rule.get("proposal"),
                rationale=translation.get("note") or rule.get("rationale", ""),
                # Moving the callers costs them the dialect this backend
                # speaks, which is read off the asset rather than stated once.
                options=_options_of(rule, {
                    "move-callers": f"Callers move to {', '.join(translation.get('backend') or [])}.",
                }),
                evidence={"translation": translation},
                blocking=rule.get("blocking", True),
            )
        elif translation.get("status") == "indeterminate":
            rule = DIALECT_INDETERMINATE.decide(
                self.caps.asset_rules(), translation="indeterminate") or {}
            self._add(
                item_id=ids.item(asset_id, "dialect"),
                source={"assetId": asset_id, "assetKind": "modelApi", "aspect": "callerDialect"},
                kind=rule.get("answer", "supply"),
                verdict=rule.get("verdict", "partial"),
                capability_id=rule.get("capabilityId"),
                rationale=translation.get("note") or rule.get("rationale", ""),
                options=_options_of(rule),
                evidence={"translation": translation},
                blocking=rule.get("blocking", True),
            )

    def _pool_affinity(self, model: dict[str, Any]) -> None:
        """Raise a migration decision only when the APIM pool uses session affinity."""
        routing = model.get("routing") or {}
        affinity = routing.get("sessionAffinity")
        if not affinity:
            return
        asset_id = model["id"]
        rule = SESSION_AFFINITY_RULE.decide(self.caps.asset_rules()) or {}
        evidence = {"apimSessionAffinity": affinity}
        if entry := self.caps.service_only_entry("alias-session-affinity"):
            evidence["targetSupports"] = True
            for key, field in (("targetProperty", "property"), ("authoring", "authoring"),
                               ("note", "evidence")):
                if field in entry:
                    evidence[key] = entry[field]
        self._add(
            item_id=ids.item(asset_id, "sessionAffinity"),
            source={"assetId": asset_id, "assetKind": "modelApi", "aspect": "sessionAffinity"},
            kind=rule.get("answer", "choose"),
            verdict=rule.get("verdict", "gap"),
            capability_id=rule.get("capabilityId", "alias.create"),
            proposal=rule.get("proposal", "accept-loss"),
            rationale=rule.get("rationale") or "This tool cannot migrate the pool's session affinity.",
            options=_options_of(rule),
            evidence=evidence,
            blocking=True,
        )

    def _enumerate_models(
        self, model: dict[str, Any], models: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Ask which models a passthrough API exposes, and build them once answered.

        APIM does not record the catalogue behind a passthrough backend, so the
        models have to come from the provider's own catalogue endpoint or from
        the operator. Either way the answer lands in this item's decision, and
        generation has to read it back: nothing else in the inventory knows
        those models exist. Raising the question and ignoring the answer left a
        settled item that registered nothing, under a provider that published
        no models at all.
        """
        asset_id = model["id"]
        catalogue = models.get("catalogue") or []
        if catalogue:
            # The catalogue has been read, so nobody has to type names -- but it
            # lists what exists, not what each one can serve, and publishing a
            # model that cannot serve the route is a decision rather than a
            # detail. Confirming is one step; pruning is an edit to the same list.
            sample = ", ".join(str(name) for name in catalogue[:6])
            more = f" and {len(catalogue) - 6} more" if len(catalogue) > 6 else ""
            rule = CATALOGUE_RULE.decide(self.caps.asset_rules(), catalogueFetched=True) or {}
            # Listing them costs nothing to say except how many there are, which
            # is this catalogue's count.
            options = _options_of(rule, {
                "list-models":
                    f"Publish the {len(catalogue)} the catalogue returned; drop any that cannot "
                    "serve an inference route by editing `decision.models`.",
            })
            proposal = rule.get("proposal", "list-models")
            rationale = (
                f"The catalogue at {models.get('resolvedFrom')} returned {len(catalogue)} model(s): "
                f"{sample}{more}. It states no modality, so whether each one serves an inference "
                "route is not established -- an image or speech model published here would fail at "
                "the upstream."
            )
        else:
            # A provider with a catalogue endpoint has an actionable default:
            # fetch it rather than ask someone to type model names. Which is
            # which is the rule's to say, so the two cases are two rules.
            # One call. It used to be two: ask with this provider's source, and
            # if no rule named it, ask again with None to reach the rule that
            # pins no source. That second call was how the file emulated
            # specificity -- a rule saying nothing about `discoverySource` could
            # only be reached by claiming the provider had none. Both rules
            # apply now, and what they say together is the decision.
            rule = CATALOGUE_RULE.decide(
                self.caps.asset_rules(), catalogueFetched=False,
                discoverySource=models.get("discoverySource"),
            )
            options = _options_of(rule)
            proposal = rule.get("proposal", "list-models")
            rationale = (" ".join(models.get("notes") or []) or rule.get("rationale", ""))

        item = self._add(
            item_id=ids.item(asset_id, "models"),
            source={"assetId": asset_id, "assetKind": "modelApi", "aspect": "modelCatalogue"},
            kind=rule.get("answer", "supply"),
            verdict=rule.get("verdict", "partial"),
            capability_id=rule.get("capabilityId", "model.create"),
            proposal=proposal,
            rationale=rationale,
            options=options,
            evidence={
                "discoverySource": models.get("discoverySource"),
                "catalogue": catalogue,
                "notes": models.get("notes"),
            },
            blocking=rule.get("blocking", True),
        )

        decision = self._settled(item["id"])
        if not decision or decision.get("value") in {"retain-in-apim", "block", None}:
            return []
        names = [str(name).strip() for name in decision.get("models") or [] if str(name).strip()]
        if not names:
            # The decision settled on migrating but named nothing to migrate.
            # Silently registering nothing would read as a completed decision.
            item["plannerGap"] = (
                f"This item is settled as `{decision.get('value')}` but names no models, so "
                "nothing can be registered. Set `decision.models` to the model names, or "
                "choose `retain-in-apim`."
            )
            return []

        # Which routes each model serves is not in the decision, and a catalogue
        # does not carry it either -- the OpenAI `/v1/models` response has no
        # capabilities field. The provider's protocol is readable, and it fixes
        # the inference route; anything beyond that is per-model and left alone.
        provider = self._provider_by_backend.get(_backend_id(model)) or {}
        mapped = dialect_target(provider.get("apiDialect"))
        if not mapped:
            item["plannerGap"] = (
                f"{len(names)} model(s) were named, but the protocol of provider "
                f"`{provider.get('id') or _provider_name(model)}` could not be resolved "
                f"(apiDialect={provider.get('apiDialect')!r}), so neither apiFormat nor a route "
                "can be derived for them. This is a collector gap: the provider's dialect should "
                "be readable from its backend."
            )
            return []

        per_model = decision.get("endpoints") or {}
        item["derived"] = {
            "modelCount": len(names),
            "apiFormat": mapped["apiFormat"],
            "defaultEndpoints": mapped["supportedEndpoints"],
            "basis": (
                f"Protocol of {provider.get('id')} ({provider.get('apiDialect')}). Per-model route "
                "support is not readable from a catalogue; override in `decision.endpoints` "
                "keyed by model name."
            ),
        }
        enumerated: list[dict[str, Any]] = []
        for name in names:
            endpoints = [
                str(route) for route in (per_model.get(name) or mapped["supportedEndpoints"])
            ]
            enumerated.append({
                "modelName": name,
                "deploymentName": name,
                "enumerated": True,
                # Carried here too, so every resolved record names its routes
                # however it was discovered. An enumerated model takes them
                # from the provider's protocol, so this is only empty if the
                # operator overrode `decision.endpoints` with nothing.
                "inferenceRoutes": endpoints,
                "target": {
                    "supportedEndpoints": endpoints,
                    "apiFormat": mapped["apiFormat"],
                    # A Custom provider has no backing ARM deployment, so a
                    # registration carries the model name alone. Confirmed against
                    # a live gateway, whose Custom models read back as
                    # `deployment: {modelName: ...}` with no resourceId.
                    "deployment": {"modelName": name},
                },
            })
        return enumerated

    def _model_registration(self, model: dict[str, Any], resolved: dict[str, Any]) -> None:
        asset_id = model["id"]
        name = resolved.get("deploymentName") or resolved.get("modelName") or "model"
        target = resolved.get("target") or {}
        endpoints = target.get("supportedEndpoints") or []
        # A pooled API has one registration per member that serves the model, so
        # the provider is the member this copy lives in -- not the API's first
        # target, which would file every member's models under one account.
        provider_name = (_slug(resolved["backendId"]) if resolved.get("backendId")
                         else _provider_name(model))
        # A gateway model is named within its provider, so two members may both
        # register `gpt-4o`. Only the plan item id has to tell them apart.
        pooled = len({r.get("backendId")
                      for r in (model.get("models") or {}).get("resolved") or []}) > 1
        item_key = f"model/{name}@{provider_name}" if pooled else f"model/{name}"
        # `None` means the routes were never established -- a backend whose
        # dialect could not be read -- and `bool(None)` is False, so asking the
        # rules would answer it with "this model serves nothing", a loss nobody
        # demonstrated. SKILL.md puts an unreadable dialect on this tool rather
        # than on the operator, so it is a plannerGap below and never a rule.
        routes = resolved.get("inferenceRoutes")
        known = isinstance(routes, list)
        registration_rule = (
            MODEL_REGISTRATION_RULE.decide(self.caps.asset_rules(), inferenceRoutes=routes) or {}
        ) if known else {}
        # A model with no route is a loss to settle, not an object to build.
        # Emitting the registration anyway is what published
        # `Microsoft-Decision-1` on a route its own capabilities denied: it
        # registered, read back clean, and could only fail at the upstream.
        unpublishable = known and not routes
        item = self._add(
            item_id=ids.item(asset_id, item_key),
            source={"assetId": asset_id, "assetKind": "modelApi", "aspect": f"model:{name}"
                    + (f"@{provider_name}" if pooled else "")},
            kind=registration_rule.get("answer"),
            verdict=registration_rule.get("verdict", "native"),
            capability_id=registration_rule.get("capabilityId", "model.create"),
            proposal=registration_rule.get("proposal"),
            options=_options_of(registration_rule),
            blocking=registration_rule.get("blocking", False),
            rationale=(
                registration_rule.get("rationale") if unpublishable
                else f"Registers {resolved.get('modelName')} named in this API's model catalogue decision."
                if resolved.get("enumerated")
                else f"Registers {resolved.get('modelName')} from a resolved deployment."
            ),
            evidence={
                "modelName": resolved.get("modelName"),
                "modelVersion": resolved.get("modelVersion"),
                # What this model says it serves. On a gap item it is the whole
                # case, so the routes it is being measured against are carried
                # beside it rather than left at the top of the plan.
                "declaredEndpoints": endpoints,
                **({"publishableRoutes": list(self.caps.publishable_routes())}
                   if unpublishable else {}),
            },
            target=None if unpublishable else {
                "capability": "model.create",
                "objects": [{
                    "name": _slug(name),
                    # The service requires a display name -- `model create`
                    # without one is rejected with "The displayName property is
                    # required" -- and the deployment name as the source spells
                    # it is the one an operator will recognise, which is what
                    # the hand-written migrated-gateway template titles a model
                    # with too. Not the slug above: `_slug` keeps only what
                    # follows a colon, so a deployment named `gpt-4o:2024-08-06`
                    # would be titled `2024-08-06` and read as nothing at all.
                    "displayName": name,
                    "providerName": provider_name,
                    # A resolved deployment implies its format from the routes it
                    # serves; an enumerated model carries the one its provider's
                    # protocol fixes, which the routes alone cannot distinguish.
                    "apiFormat": target.get("apiFormat") or _api_format(endpoints),
                    "deploymentConfig": target.get("deployment") or {},
                    "supportedEndpoints": endpoints,
                }],
            },
        )
        if "inferenceRoutes" not in resolved:
            # An inventory collected before the routes were read off the model.
            # Absent is not null: null is a dialect that could not be read, and
            # this is a record from a collector that did not ask. Its
            # `supportedEndpoints` came from reading capability keys and
            # ignoring their values, so they may name a route the model denies
            # -- which is the defect itself, and nothing in the record can tell
            # you which. Only a re-collect can answer it.
            item["plannerGap"] = (
                f"`{resolved.get('modelName')}` was collected before a model's inference routes "
                "were read from what it declares, so its endpoints may name one the model "
                "denies. Re-run `collect` and plan again."
            )
        elif not known:
            # Not a loss to accept and not a question for the operator: the
            # routes were never established, which only happens when a
            # backend's dialect could not be read. `model create` without
            # `--supported-endpoints` takes the gateway's default, so letting
            # this through registers the model on a route nobody established.
            item["plannerGap"] = (
                f"`{resolved.get('modelName')}` has no inference route, because its backend's "
                "dialect could not be read. `model create` requires one and would otherwise "
                "fall back to the gateway's default. Resolve the dialect in the inventory "
                "rather than registering it on a guess."
            )

    def _alias_naming(self, model: dict[str, Any], registrations: list[dict[str, Any]]) -> None:
        """One naming decision per API, not one per model.

        The callable name is not in APIM -- it arrives in the request body -- so
        every model needs one. Asked per model, a provider exposing a catalogue of
        fifty turns into fifty questions whose answer is "the model's own name".
        It is one decision with a per-model default that can be overridden.
        """
        asset_id = model["id"]
        item_id = ids.item(asset_id, "aliasNames")
        # `override` was offered on every one of these items and read by
        # nothing: the names came from the registrations either way, so an
        # operator who supplied their own got the defaults and no warning.
        settled = self._settled(item_id)
        overrides = {
            str(proposed): str(name).strip()
            for proposed, name in ((settled or {}).get("names") or {}).items()
            if str(name).strip()
        }
        # One alias per callable name, fronting every pool member that serves it.
        # A load-balanced API registers the same model once per account, and an
        # alias per registration would have published the name twice, each
        # pointing at one account -- the second quietly overwriting the first and
        # the pool's traffic split lost with it.
        grouped: dict[str, list[dict[str, Any]]] = {}
        for entry in registrations:
            grouped.setdefault(
                str(entry.get("deploymentName") or entry.get("modelName")), []
            ).append(entry)

        members = [
            {
                "modelName": copies[0].get("modelName"),
                "proposedAliasName": alias_name,
                # What clients will actually send. The same as the proposal
                # unless this item was settled on `override`, which names it.
                "aliasName": overrides.get(alias_name, alias_name),
                "supportedEndpoints": (copies[0].get("target") or {}).get("supportedEndpoints") or [],
                "backends": [
                    {
                        "providerName": (_slug(copy["backendId"]) if copy.get("backendId")
                                         else _provider_name(model)),
                        # APIM pools weight 0-1000 and the target takes 1-100, so
                        # a share is carried across only when it already fits.
                        "priority": copy.get("poolPriority") if copy.get("poolPriority") is not None else 0,
                        "weight": copy.get("poolWeight") if copy.get("poolWeight") is not None else 100,
                    }
                    for copy in copies
                ],
            }
            for alias_name, copies in grouped.items()
        ]
        sample = ", ".join(str(member["proposedAliasName"]) for member in members[:4])
        more = f" and {len(members) - 4} more" if len(members) > 4 else ""

        # A pooled API balances across members, but only a model deployed in
        # every member can actually be balanced. APIM splits traffic blind and
        # fails on the members that lack it; the gateway routes to where the
        # model is. That is better behaviour and a different one, so it is said
        # rather than left for someone to notice in production.
        pooled = max((len(m["backends"]) for m in members), default=1) > 1
        partial = [m["proposedAliasName"] for m in members if len(m["backends"]) == 1] if pooled else []
        balance = ""
        if pooled:
            balance = (
                f" This API load-balances across {max(len(m['backends']) for m in members)} backends; "
                "each alias carries the pool's priority and weight."
            )
            if partial:
                balance += (
                    f" {len(partial)} of them are deployed in only one member "
                    f"({', '.join(str(name) for name in partial[:3])}"
                    f"{'...' if len(partial) > 3 else ''}), so those route to that member alone "
                    "instead of being split."
                )
        rule = ALIAS_NAMES_RULE.decide(self.caps.asset_rules(), role="modelApi") or {}
        item = self._add(
            item_id=item_id,
            source={"assetId": asset_id, "assetKind": "modelApi", "aspect": "aliasNames"},
            kind=rule.get("answer", "supply"),
            verdict=rule.get("verdict", "partial"),
            capability_id=rule.get("capabilityId", "alias.create"),
            proposal=rule.get("proposal", "use-model-names"),
            # What an alias name is holds for every API, so it is said once in
            # the rule; which names are proposed is this API's models. The two
            # sentences were both written here, and the rule's copy was read by
            # nobody.
            rationale=" ".join(filter(None, [
                rule.get("rationale"),
                f"Proposed for {len(members)} model(s): {sample}{more}." + balance,
            ])),
            options=_options_of(rule),
            evidence={"members": members, "count": len(members),
                      "pooled": pooled, "singleMemberModels": partial},
            target={
                "capability": "alias.create",
                "objects": [
                    {
                        "routingName": member["aliasName"],
                        "backendModels": [{
                            # The registered model's name, which is the
                            # proposal: renaming what callers send must not
                            # repoint the alias at a model that was never
                            # registered under that name.
                            "modelName": _slug(str(member["proposedAliasName"])),
                            # Resolved against the gateway during the aliases
                            # phase: a model's ARM id is a runtime fact.
                            "providerName": backend["providerName"],
                            "resourceId": None,
                            "priority": backend["priority"],
                            "weight": backend["weight"],
                        } for backend in member["backends"]],
                        "supportedEndpoints": member["supportedEndpoints"],
                    }
                    for member in members
                ],
            },
        )
        if (settled or {}).get("value") == "override" and not overrides:
            # Settled on supplying names and supplying none. The aliases would
            # be created under the proposals, which is the answer the operator
            # explicitly did not choose.
            item["needsFact"] = {
                "what": "the names clients will send",
                "how": (
                    'Set `decision` to {"value": "override", "names": {"<proposed>": "<yours>"}}, '
                    "keyed by the proposed name in `evidence.members[].proposedAliasName`. Only "
                    "the names you list change; the rest keep their proposal. The model each "
                    "alias points at is unaffected -- it is registered under the proposed name, "
                    "and renaming what callers send does not repoint it."
                ),
            }

    def _mcp(self, server: dict[str, Any]) -> None:
        asset_id = server["id"]
        pattern = server.get("pattern")
        contracts = projected_contracts(server)
        rule = MCP_BY_PATTERN.decide(
            self.caps.asset_rules(), type="mcp", pattern=pattern,
            projectedContracts=contracts,
        )
        if rule:
            endpoints, unshaped = _mcp_endpoints(server)
            self._add(
                item_id=ids.item(asset_id, "registration"),
                source={"assetId": asset_id, "assetKind": "mcpServer", "aspect": "registration"},
                kind=rule.get("answer"),
                verdict=rule["verdict"],
                capability_id=rule.get("capabilityId"),
                proposal=rule.get("proposal"),
                # The rule states the mapping; the sentences after it say what
                # this inventory makes of it -- which contract could not be
                # shaped, and how much wider the exported document is than the
                # tools APIM projects. Both are facts about this source and not
                # about the gateway, which is the line rules.json draws.
                rationale=" ".join(filter(None, [
                    rule.get("rationale")
                    or f"A {pattern} MCP server registers as a tool server with its upstream endpoints.",
                    _unshaped_note(unshaped),
                    _widening_note(server, self._api_by_id),
                ])),
                options=_options_of(rule),
                evidence={
                    "pattern": pattern, "upstream": server.get("upstream"),
                    **({"openApiSources": _contract_evidence(server)}
                       if server.get("openApiSources") else {}),
                },
                target={
                    "capability": "mcp.create",
                    "objects": [_mcp_object(asset_id, endpoints, unshaped)],
                } if rule["verdict"] in {"native", "partial"} else {},
                blocking=rule["verdict"] == "gap",
            )
        discovery_record = server.get("toolDiscovery") or {}
        discovery = discovery_record.get("status")
        if discovery == "complete" and discovery_record.get("policiesApplied") is False:
            # The list came from the upstream with the API's policies bypassed, so
            # it can be broader than what callers reach through the gateway.
            # Treating it as settled would publish tools APIM currently withholds.
            bypass_rule = TOOL_EXPOSURE_BYPASSED.decide(
                self.caps.asset_rules(), type="mcp",
                toolsFromGateway=discovery_record.get("policiesApplied"),
            ) or {}
            self._add(
                item_id=ids.item(asset_id, "tools"),
                source={"assetId": asset_id, "assetKind": "mcpServer", "aspect": "toolExposure"},
                kind=bypass_rule.get("answer", "supply"),
                verdict=bypass_rule.get("verdict", "partial"),
                proposal=bypass_rule.get("proposal", "accept-as-listed"),
                rationale=(
                    f"{discovery_record.get('discoveredCount')} tools were listed directly from the "
                    "upstream because the gateway route was unavailable, so the API's policies did "
                    "not run. APIM may be withholding some of these from callers today."
                ),
                options=_options_of(bypass_rule),
                evidence={"toolDiscovery": discovery_record,
                          "tools": [tool.get("name") for tool in server.get("tools") or []]},
                blocking=True,
            )
        if discovery == "runtimeOnly":
            tool_rule = MCP_BY_TOOL_DISCOVERY.decide(
                self.caps.asset_rules(), type="mcp", toolDiscovery="runtimeOnly"
            ) or {}
            self._add(
                item_id=ids.item(asset_id, "tools"),
                source={"assetId": asset_id, "assetKind": "mcpServer", "aspect": "toolExposure"},
                kind=tool_rule.get("answer", "supply"),
                verdict=tool_rule.get("verdict", "gap"),
                proposal=tool_rule.get("proposal", "accept-all"),
                rationale=tool_rule.get("rationale", ""),
                options=_options_of(tool_rule),
                evidence={"toolDiscovery": server.get("toolDiscovery")},
            )

    def _agent(self, agent: dict[str, Any]) -> None:
        rule = AGENT_RULE.decide(self.caps.asset_rules(), type="a2a") or {}
        self._add(
            item_id=ids.item(agent["id"], "registration"),
            source={"assetId": agent["id"], "assetKind": "agent", "aspect": "registration"},
            kind=rule.get("answer", "choose"),
            verdict=rule.get("verdict", "gap"),
            proposal=rule.get("proposal", "retain-in-apim"),
            rationale=rule.get("rationale", ""),
            options=_options_of(rule),
            evidence={"hosting": agent.get("hosting"), "agent": agent.get("agent")},
        )

    # ----------------------------------------------------------- policies

    def _policies(self) -> None:
        """One item per distinct policy treatment, batched across what it governs.

        Driven by what each asset's policy actually resolves to, rather than by
        walking policy documents as though every scope were one that runs. A
        fragment is not: read as a scope of its own it covered no API, so a
        policy an operator had factored out of four APIs reached none of them.
        Asking `policy.PolicyGraph` instead makes the fragment, the `<base />`
        an API omits, the operation scope and the workspace one question with
        one answer -- the same answer `collect` gets.

        Every element in the inventory still leaves a count behind, in
        `policyCoverage`, walked document by document. That walk is what keeps
        the tally a sum over the inventory rather than over whatever this
        happened to look at.
        """
        graph = self.graph()
        terminal = self.caps.terminal_policy_rule()
        # One entry per element per route it reaches an asset by. The route is
        # part of the key because a fragment included plainly by one API and
        # inside a `choose` by another is two different claims about the same
        # element, and the conditional one is not `handled`.
        governed: dict[tuple[int, bool], list[tuple[dict[str, Any], policy_mod.Occurrence]]] = {}
        routing: dict[str, list[policy_mod.Occurrence]] = {}
        aliases = routing_aliases(self.items)
        for asset, api, workspace in self._policy_assets():
            reached = self._governing(graph, asset=asset, api=api, workspace=workspace)
            self._record_arrivals(asset["id"], reached)
            if asset["id"] in aliases:
                routing[asset["id"]] = [o for o in reached if o.name == "set-backend-service"]
            for occurrence in reached:
                # Keyed on the element itself, not on where it is written: the
                # graph hands back the record the inventory holds, so identity
                # is exact where a document-and-path pair only almost is.
                key = (id(occurrence.element), occurrence.under_conditional)
                governed.setdefault(key, []).append((asset, occurrence))

        batches: dict[str, dict[str, Any]] = {}
        dispositions: dict[int, str] = {}
        for (element_id, conditional), hits in governed.items():
            element = hits[0][1].element
            if not _is_policy_statement(element):
                continue
            has_expression = bool(element.get("expressionIds"))
            # Every rule that applies, added up. `underConditional` is the
            # caller's, not the element's: a fragment included inside a
            # `choose` runs conditionally however unconditionally its own body
            # reads, which is why it is keyed into `governed` above.
            matched = self.caps.policy_rules(
                element["name"], family=element.get("family", ""), has_expression=has_expression,
                credential_parameter=element.get("credentialParameter"),
                under_conditional=conditional,
            )
            rule = dispatch.combine(matched)
            if not rule:
                # Unreachable while rules.json carries a terminal rule, and
                # counted rather than deleted because that is a property of
                # the data, which `compile` enforces and this does not.
                _note(dispositions, element_id, "unresolved")
                continue
            # Analysed before it is excluded, because carriage is a claim about
            # this migration and not every element it covers makes it true. A
            # backend chosen inside a `choose` was excluded on the strength of
            # an alias pool that holds the backends and not the logic that
            # picked among them, and left no trace in the plan.
            rule = _apply_partial_when(rule, element, under_conditional=conditional)
            rule = self._apply_uncarried(rule, hits)
            if rule["verdict"] in {"notApplicable", "handled"} or rule.get("carriedBy"):
                # `carriedBy` survived `_apply_uncarried`, so the promise held
                # and another item raises this. The bucket is named for the
                # verdict that used to carry both meanings at once.
                _note(dispositions, element_id,
                      "handled" if rule.get("carriedBy") else rule["verdict"])
                continue
            # An unrecognised element still becomes an item -- it is counted
            # apart because reaching the terminal rule says the vocabulary
            # has grown, which is not the same as having been mapped.
            _note(dispositions, element_id,
                  "unrecognised" if matched == [terminal] else "classified")
            for asset, occurrence in hits:
                can_translate = (
                    occurrence.name == "set-backend-service"
                    and asset["id"] in routing
                    and any(option["value"] == TRANSLATE_TO_CEL for option in _options_of(rule))
                )
                signature = (
                    f"cel-routing/{asset['id']}" if can_translate
                    else _policy_signature(element, rule, has_expression)
                )
                batch = batches.setdefault(signature, {
                    "rule": rule, "element": element, "hasExpression": False, "members": [],
                    "routingAsset": asset["id"] if can_translate else None,
                })
                batch["hasExpression"] |= has_expression
                batch["members"].append({
                    # Where the element is written, which is where an operator
                    # reads it, and what it governs, which is what carries it.
                    # Both, because a fragment is the first and never the second.
                    "policyId": occurrence.policy_id,
                    "scope": _level_of(self._policy_document(occurrence.policy_id)),
                    "scopeName": _name_of(self._policy_document(occurrence.policy_id)),
                    # The scope whose chain pulled this in, which is the asset's
                    # own or something wider. A fragment is never either, so
                    # asking the document the element is written in made
                    # extracting a policy into a fragment change the answer.
                    "governedAt": occurrence.site_level,
                    "governedBy": occurrence.site_policy_id,
                    # The includes traversed. Part of the member's identity,
                    # because one API can include one fragment twice and those
                    # are two members with everything else in common -- keyed
                    # without it, one overwrote the other's digest and adding a
                    # third include left the decision reading as unchanged.
                    "arrival": list(occurrence.arrival),
                    "path": occurrence.path,
                    "assetId": asset["id"],
                    "section": occurrence.section,
                    "via": list(occurrence.via),
                    "underConditional": occurrence.under_conditional,
                    "element": element["name"],
                    "attributes": {
                        key: value for key, value in (element.get("attributes") or {}).items()
                        if not can_translate or not _is_expression(value)
                    },
                })

        self._count_policy_coverage(dispositions, {key for key, _ in governed})

        for signature, batch in sorted(batches.items()):
            rule = batch["rule"]
            element = batch["element"]
            members = batch["members"]
            asset_id = batch["routingAsset"]
            evidence = {
                "element": element["name"],
                "target": rule.get("target"),
                "hasExpression": batch["hasExpression"],
                "occurrences": len(members),
                "members": members,
            }
            options = _options_of(rule) or _loss_options(rule["verdict"])
            if asset_id:
                evidence["celRouting"] = {
                    "assetId": asset_id,
                    "source": self._routing_source(routing[asset_id]),
                    "aliases": [
                        {"routingName": alias["routingName"],
                         "backendModels": [dict(backend) for backend in alias["backendModels"]]}
                        for alias in aliases[asset_id]
                    ],
                }
            else:
                options = [o for o in options if o["value"] != TRANSLATE_TO_CEL]
            self._add(
                item_id=ids.item("policy", signature),
                source={"assetId": None, "assetKind": "policy", "aspect": element["name"]},
                kind=rule.get("answer", "choose"),
                verdict=rule["verdict"],
                capability_id=rule.get("capabilityId"),
                proposal=rule.get("proposal"),
                # A native mapping needs no argument, but it still has to say what
                # it does -- an item with a blank rationale is unreviewable.
                rationale=rule.get("rationale")
                or (
                    f"`{element['name']}` maps to the target's `{rule['target']}` policy."
                    if rule.get("target")
                    else f"`{element['name']}` is carried by another object."
                ),
                options=options,
                evidence=evidence,
                target=self._policy_target(
                    rule, members, item_id=ids.item("policy", signature)),
                blocking=rule["verdict"] == "gap",
            )

    def _routing_source(self, occurrences: list[policy_mod.Occurrence]) -> dict[str, Any]:
        """Capture each selection and its enclosing branch tables, including earlier siblings."""
        expressions: dict[str, dict[str, Any]] = {}
        documents: dict[str, dict[str, dict[str, Any]]] = {}

        def capture(policy_id: str, element: dict[str, Any], *attributes: str) -> dict[str, Any]:
            document = self._policy_document(policy_id)
            refs = element.get("expressionIds") or []
            for record in document.get("expressions") or []:
                if record["id"] in refs:
                    expressions[record["id"]] = record
            show_expressions = bool(refs) and all(
                _full_routing_expression(expressions.get(ref, {})) for ref in refs
            )
            values = {key: value for key, value in (element.get("attributes") or {}).items()
                      if key in attributes}
            return {
                "policyId": policy_id, "path": element.get("path"), "expressionIds": refs,
                "attributes": {key: value for key, value in values.items()
                               if show_expressions or not _is_expression(value)},
                # Inventory expression ids normalize whitespace, including inside literals.
                "attributesDigest": digest(values),
            }

        def enclosing(policy_id: str, path: str) -> list[dict[str, Any]]:
            if policy_id not in documents:
                documents[policy_id] = {e["path"]: e for e in
                                        self._policy_document(policy_id).get("elements") or []}
            elements = documents[policy_id]
            tables = []
            parts = path.split("/")
            for index, part in enumerate(parts[:-1]):
                if not part.startswith("choose["):
                    continue
                choice = "/".join(parts[:index + 1])
                branches = [
                    capture(policy_id, branch, "condition")
                    for branch_path, branch in elements.items()
                    if branch_path.rpartition("/")[0] == choice
                    and branch["name"] in {"when", "otherwise"}
                ]
                tables.append({
                    "policyId": policy_id, "path": choice,
                    "selectedBranch": "/".join(parts[:index + 2]),
                    "branches": branches,
                })
            return tables

        selections = []
        for occurrence in occurrences:
            sites = [site.split("#", 1) for site in occurrence.arrival]
            sites.append([occurrence.policy_id, occurrence.path])
            selections.append({
                **capture(occurrence.policy_id, occurrence.element, "backend-id", "base-url"),
                "section": occurrence.section,
                "arrival": list(occurrence.arrival),
                "choices": [table for policy_id, path in sites for table in enclosing(policy_id, path)],
            })
        return {"selections": selections, "expressions": list(expressions.values())}

    def _apply_cel_routing(self, items: list[dict[str, Any]]) -> None:
        aliases = routing_aliases(items)
        for item in items:
            decision = item.get("decision")
            value = decision.get("value") if isinstance(decision, dict) else decision
            if item["status"] != ADAPTED or value != TRANSLATE_TO_CEL:
                continue
            evidence = item["evidence"].get("celRouting") or {}
            targets = aliases.get(evidence.get("assetId"), [])
            try:
                conditions = routing_conditions(decision, evidence, targets)
            except ValueError as exc:
                item["plannerGap"] = f"Invalid CEL routing proposal: {exc}"
                continue
            for alias in targets:
                for backend in alias["backendModels"]:
                    when = conditions[routing_backend_key(alias, backend)]
                    if when is not None:
                        backend["when"] = when

    def _policy_fragments(self, structural: list[dict[str, Any]]) -> None:
        """What became of each policy fragment, said once per fragment.

        AI Gateway has no policy composition: not fragments, not includes, not
        inheritance. So a fragment has one fate -- dissolved into every scope
        that includes it -- and the only question is whether the dissolution
        keeps what the fragment meant. An item per fragment is what makes that
        answerable without reading the policies it contributed and working
        backwards.
        """
        graph = self.graph()
        # A fragment that could not be read contributes no elements, so it
        # arrives nowhere and would read as one nothing includes. What says
        # otherwise is the forward walk, which records the name it could not
        # resolve where it tried to resolve it.
        unreadable = set(self._unreadable_fragments)
        # APIM has a policyFragments resource, so that is the object these rules
        # are about. Selecting `policies[]` and filtering it to `scope.level ==
        # "fragment"` in `graph.fragments()` meant the rule named every policy
        # document and only ever saw one kind, with the narrowing in code where
        # nobody reading the rule could see it.
        for fragment in (self.inventory.get("apim") or {}).get("policyFragments") or []:
            policy_id = fragment.get("policyId")
            name = fragment.get("name") or ""
            sites = _unique_arrivals(self._fragment_arrivals.get(policy_id) or [])
            sections = {site["section"] for site in sites}
            if policy_id in unreadable:
                # Collected, included, and unreadable. It has no elements to
                # dissolve and nobody can say what it carried, so it is the
                # same unknown as a `fragment-id` naming nothing -- and a
                # dissolution reported as clean would be the stronger claim of
                # the two that is false.
                disposition = "unresolved"
            elif not sites:
                disposition = "unreferenced"
            elif any(site["underConditional"] for site in sites):
                disposition = "conditional"
            elif len(sections) > 1:
                disposition = "splitSection"
            else:
                disposition = "dissolved"
            rule = STRUCTURAL_POLICY_FRAGMENTS.decide(
                structural, disposition=disposition
            ) or {}
            self._add(
                item_id=ids.item("fragment", policy_id),
                source={"assetId": policy_id, "assetKind": "policyFragment", "aspect": name},
                kind=rule.get("answer"),
                verdict=rule.get("verdict", "handled"),
                proposal=rule.get("proposal"),
                rationale=rule.get("rationale", ""),
                options=_options_of(rule),
                evidence={
                    "fragment": name,
                    "disposition": disposition,
                    "elementCount": fragment.get("elementCount"),
                    "parseError": fragment.get("parseError"),
                    "sections": sorted(sections),
                    # Whether operation policies were collected decides what
                    # "nothing includes it" is worth: an operation can include a
                    # fragment, and those documents are read only when asked for.
                    "operationPoliciesCollected": self._operation_policies_collected(),
                    "includedBy": sites,
                },
                blocking=rule.get("blocking", False),
                cannot_accept=rule.get("cannotAccept", False),
            )

        # From what the selected assets actually resolve to, not from every
        # include reference in the inventory. An unreferenced fragment naming a
        # missing one governs nothing, and blocking a migration on it would be
        # a decision about a workload nobody is moving.
        # Every reference that resolved to no document at all. A fragment this
        # inventory holds but could not read is reported on its own item,
        # above, and is tracked by document rather than by name so that an `hr`
        # API naming `limits` when only `finance/limits` exists is still
        # reported here -- the two are not the same fragment, and matching them
        # by name left the unknown policy unmentioned.
        for missing in sorted(set(self._unresolved_fragments)):
            rule = STRUCTURAL_POLICY_FRAGMENTS.decide(
                structural, disposition="unresolved"
            ) or {}
            self._add(
                item_id=ids.item("fragment", f"unresolved/{missing}"),
                source={"assetId": None, "assetKind": "policyFragment", "aspect": missing},
                kind=rule.get("answer", "supply"),
                verdict=rule.get("verdict", "gap"),
                rationale=rule.get("rationale", ""),
                options=_options_of(rule),
                evidence={"fragment": missing, "disposition": "unresolved"},
                blocking=rule.get("blocking", True),
                cannot_accept=rule.get("cannotAccept", True),
            )

    def _operation_policies_collected(self) -> bool:
        options = (self.inventory.get("collection") or {}).get("options") or {}
        return bool(options.get("operationPolicies"))

    def graph(self) -> policy_mod.PolicyGraph:
        """Which policy governs which API, asked the same way `collect` asks it.

        Built from the inventory alone: inclusion and inheritance are already
        elements in the documents, so this needs no field the collector does
        not write and no second walk to re-derive them.
        """
        if self._graph is None:
            self._graph = policy_mod.PolicyGraph(
                (self.inventory.get("apim") or {}).get("policies") or [],
                products=(self.inventory.get("apim") or {}).get("products") or [],
            )
        return self._graph

    def _record_arrivals(self, asset_id: str, occurrences) -> None:
        """What reached one asset through a fragment, and how.

        Taken from the resolution rather than from the include references in
        the documents, because a reference is not an arrival: one written in a
        policy every migrated API overrides, or on an API this migration
        excludes, names a fragment that governs nothing here. Reading them
        syntactically raised decisions -- and blocking ones -- about workloads
        nobody is moving.
        """
        for occurrence in occurrences:
            for fragment_id in occurrence.via:
                self._fragment_arrivals.setdefault(fragment_id, []).append({
                    "assetId": asset_id,
                    "policyId": occurrence.site_policy_id,
                    "scopeLevel": occurrence.site_level,
                    "section": occurrence.section,
                    "via": list(occurrence.via),
                    "underConditional": occurrence.under_conditional,
                })

    def _governing(self, graph, *, asset, api, workspace):
        """Everything that runs for one API, its own operations included.

        An operation is a scope of its own, and the chain only reaches it when
        asked. Left out, an operation-scoped token limit raised no item at all
        and was counted as governing nothing -- a quieter version of the
        stranding this change exists to end.

        Which resolution answers depends on whether the operations speak for
        all of the API's traffic. When every operation carries a policy of its
        own, each is resolved through the whole chain and the API's own
        resolution is not added: an operation that omits `<base />` overrides
        what is above it, and taking the API's resolution anyway would report a
        limit on traffic nothing applies it to -- and could block a migration
        on a fragment no request reaches. Otherwise some traffic arrives at an
        operation with no policy, which inherits, so the API's resolution is
        what governs it and the operations add only their own elements.
        """
        declared = [
            operation.get("name")
            for operation in ((asset.get("endpoints") or {}).get("operations") or [])
            if operation.get("name")
        ]
        with_policy = graph.operations_of(api=api, workspace=workspace)
        covered = bool(declared) and set(declared) <= set(with_policy)

        occurrences: list[policy_mod.Occurrence] = []

        def take(resolution: policy_mod.Resolution) -> None:
            occurrences.extend(resolution.occurrences)
            self._unresolved_fragments.extend(resolution.unresolved_fragments)
            self._unreadable_fragments.extend(resolution.unreadable_fragments)

        if not covered:
            take(graph.governing(api=api, workspace=workspace))
        for operation in with_policy:
            take(graph.governing(
                api=api, workspace=workspace, operation=operation,
                levels=policy_mod.SCOPE_CHAIN if covered else ("operation",),
            ))
        # Several operations inherit the same scopes above them, and each
        # resolution returns that inheritance in full. Without this the API's
        # own elements would be one member per operation, and the policy would
        # be applied -- and counted -- once for each.
        return policy_mod.unique_occurrences(occurrences)

    def _policy_assets(self):
        """The assets a policy can govern, with the source API each came from."""
        assets = self.inventory.get("assets") or {}
        for kind in ("models", "mcpServers", "agents"):
            for asset in assets.get(kind) or []:
                yield asset, (asset.get("source") or {}).get("name") or "", asset.get("workspace")

    def _policy_document(self, policy_id: str) -> dict[str, Any]:
        if not self._policy_index:
            self._policy_index = {
                document["id"]: document
                for document in (self.inventory.get("apim") or {}).get("policies") or []
            }
        return self._policy_index.get(policy_id) or {}

    def _apply_uncarried(
        self, rule: dict[str, Any], hits: list[tuple[dict[str, Any], Any]]
    ) -> dict[str, Any]:
        """Demote a `handled` rule whose carrier was never raised.

        `handled` excludes an element from the plan on the grounds that another
        item carries it. That is a claim about this migration, not about the
        element, and it is false wherever the carrying item does not exist: an
        MCP server reaches its upstream with a client certificate and has no
        model provider at all. Swallowing it there deletes the only mention of
        a credential that does not travel -- which is exactly how
        `authentication-managed-identity` came to be marked carried by a
        provider item that had never read a policy.

        So the promise is checked against the items already added. `_policies`
        runs after every asset item, so "was it raised" is answerable here and
        is not a guess.

        Demotion covers the whole element, including assets that *are* carried.
        One element is one decision, and the members name which assets it
        reaches; asking about one asset too many is the recoverable direction.
        """
        carrier = rule.get("carriedBy")
        if not carrier:
            return rule
        reaches = {asset["id"] for asset, _ in hits}
        if carrier == "modelProvider":
            carried = self._provider_carried_assets()
        elif carrier == "modelProviderIdentity":
            # A different promise from the one above, and it needs a different
            # test. A credential the target cannot express is carried when the
            # provider item *asks* about it; a managed identity is carried when
            # the provider item *registers* it, which it does whatever verdict
            # it ends up with. Tested against the gap test, an identity that
            # migrates perfectly would read as uncarried and raise a loss.
            carried = self._provider_registered_assets()
        else:
            # Nothing else declares a carrier. An unknown one is not evidence
            # that the item exists, so it is not treated as proof.
            carried = set()
        if reaches <= carried:
            return rule
        # The promise failed, so the element answers for itself -- and stops
        # claiming a carrier, which is what `_policies` reads to suppress it.
        demoted = {**rule, **(rule.get("uncarried") or {})}
        demoted.pop("carriedBy", None)
        return demoted

    def _provider_carried_assets(self) -> set[str]:
        """Assets whose upstream credential a model provider item speaks for.

        Speaking for it means raising the gap, not merely existing. A backend
        can carry a managed identity *and* a client certificate, and the
        identity wins `_AUTH_PRECEDENCE`, so the provider registers with the
        identity and says nothing about the certificate. Counting that provider
        as the carrier swallowed the certificate with nothing left asking about
        it -- the same silent drop one layer in.
        """
        raised = {
            item["source"]["assetId"] for item in self.items
            if (item.get("source") or {}).get("assetKind") == "modelProvider"
            and item.get("verdict") == "gap"
        }
        return self._assets_behind(raised)

    def _provider_registered_assets(self) -> set[str]:
        """Assets a model provider item registers at all, whatever its verdict.

        What carries a managed identity: the provider object is written with
        `authentication.kind: ManagedIdentity`, so the identity travels as
        configuration and needs no item of its own. Whether that provider also
        turned out to be a gap for some other reason does not change it.
        """
        registered = {
            item["source"]["assetId"] for item in self.items
            if (item.get("source") or {}).get("assetKind") == "modelProvider"
        }
        return self._assets_behind(registered)

    def _assets_behind(self, provider_ids: set[str]) -> set[str]:
        """Model APIs whose providers are among `provider_ids`."""
        assets = (self.inventory.get("assets") or {}).get("models") or []
        return {
            asset["id"] for asset in assets
            if any(provider_id in provider_ids for provider_id in asset.get("providerIds") or [])
        }

    def _count_policy_coverage(
        self, dispositions: dict[int, str], reached: set[int]
    ) -> None:
        """Account for every element the inventory holds, under one disposition.

        Walked over the documents rather than over what the asset pass looked
        at, because the elements that reach no asset are the ones most worth
        counting: a policy on an API this migration excludes, or in a fragment
        nothing includes, raises nothing -- and uncounted it would be absent
        from the plan rather than accounted for in it.
        """
        for document in (self.inventory.get("apim") or {}).get("policies") or []:
            for element in document.get("elements") or []:
                key = id(element)
                if not _is_policy_statement(element):
                    # Not a decision of its own: the configuration of the
                    # statement above it, which is classified in its own right.
                    disposition = "configuration"
                elif key in dispositions:
                    disposition = dispositions[key]
                elif key in reached:
                    disposition = "classified"
                else:
                    disposition = "governsNothing"
                self._count_element(disposition, document, element)

    def _count_element(
        self, disposition: str, document: dict[str, Any], element: dict[str, Any]
    ) -> None:
        """Account for one policy element under exactly one disposition.

        The ones nothing can be said about are listed as well as counted,
        because a number alone cannot be acted on: knowing that one element was
        not in the vocabulary is only useful alongside which element, and where
        it is written.
        """
        self.policy_coverage[disposition] = self.policy_coverage.get(disposition, 0) + 1
        if disposition in {"unrecognised", "unresolved"}:
            self.unrecognised_policies.append({
                "element": element["name"],
                "family": element.get("family"),
                "policyId": document["id"],
                "path": element["path"],
            })

    # --------------------------------------------------------- structural

    def _structural(self) -> None:
        apim = self.inventory.get("apim") or {}
        structural = self.caps.structural_rules()
        self._policy_fragments(structural)

        for workspace in apim.get("workspaces") or []:
            if workspace.get("name") == "default" or not workspace.get("collected"):
                continue
            rule = STRUCTURAL_WORKSPACE.decide(structural) or {}
            self._add(
                item_id=ids.item("workspace", workspace["name"]),
                source={"assetId": None, "assetKind": "workspace", "aspect": workspace["name"]},
                kind=rule.get("answer", "choose"),
                verdict=rule.get("verdict", "partial"),
                proposal=rule.get("proposal", "flatten"),
                rationale=rule.get("rationale", ""),
                options=_options_of(rule),
                evidence={"workspace": workspace},
                blocking=True,
            )

        subscriptions = apim.get("subscriptions") or []
        if subscriptions:
            rule = STRUCTURAL_SUBSCRIPTIONS.decide(structural) or {}
            scopes = sorted({entry["scope"]["level"] for entry in subscriptions})
            self._add(
                item_id=ids.item("access", "subscriptions"),
                source={"assetId": None, "assetKind": "access", "aspect": "subscriptions"},
                kind=rule.get("answer", "choose"),
                verdict=rule.get("verdict", "partial"),
                capability_id="key.create",
                proposal=rule.get("proposal", "entra-rbac"),
                rationale=rule.get("rationale", ""),
                options=_options_of(rule),
                evidence={"count": len(subscriptions), "scopeLevels": scopes},
                # Only one of the options makes keys. Settled on Entra RBAC or on
                # staying in APIM, this item is a decision with nothing to build,
                # and objects shaped for it would be keys nobody asked for.
                target=(
                    _objects_or_none("key.create", _key_objects(subscriptions))
                    if self._settled_value(ids.item("access", "subscriptions"))
                    == "gateway-key-per-consumer" else {}
                ),
                blocking=True,
            )

        if self._reports_telemetry():
            # The options are spelled out in rules.json rather than here, because
            # they differ in what they *disturb* rather than in what they cost,
            # and that is mapping knowledge: one touches a resource other
            # workloads may be reading, the next leaves every existing dashboard
            # pointing at a gateway that no longer reports to it. Which of them
            # exist is the same kind of knowledge, so it is two rules in the file
            # and one reading passed to them.
            reports_to = self._reports_to_appinsights()
            rule = STRUCTURAL_TELEMETRY.decide(
                structural, reportsToAppInsights=reports_to,
            ) or {}
            self._add(
                item_id=_TELEMETRY_ITEM,
                source={"assetId": None, "assetKind": "telemetry", "aspect": "destination"},
                kind=rule.get("answer", "choose"),
                verdict=rule.get("verdict", "partial"),
                capability_id=rule.get("capabilityId", "telemetry.create"),
                # The default is the destination that needs nothing to exist. It
                # is reached only if the rules go missing, and a default of
                # `reuse-appinsights` would then be the defect this branch was
                # built to stop: a proposal to reuse whatever happens to be there.
                proposal=rule.get("proposal", "gateway-metrics-only"),
                rationale=rule.get("rationale", ""),
                options=_options_of(rule),
                # What was found, not only what it was called. Whoever settles
                # this item asks one question -- is there an Application Insights
                # resource to point the exporter at -- and a list of logger names
                # answers it for nobody: the live run that moved this had to read
                # the component and the diagnostic settings back out of Azure to
                # find out that the answer was no.
                evidence={
                    "apimLoggers": [
                        {
                            "name": logger.get("name"),
                            "loggerType": logger.get("loggerType"),
                            "resourceId": logger.get("resourceId"),
                        }
                        for logger in self._loggers()
                    ],
                    "reportsToAppInsights": reports_to,
                    "appInsightsComponentIds": self._appinsights_components(),
                },
                target=_objects_or_none("telemetry.create",
                                        self._telemetry_objects(_TELEMETRY_ITEM)),
                blocking=False,
            )

        # The collection is APIM's name for the resource; the aspect is the item's
        # id, which does not move because the inventory renamed something. An id
        # is what carries an operator's decision across re-runs, so it answers to
        # the decision rather than to the shape of the document.
        for collection, aspect, site in (
            ("certificates", "certificates", STRUCTURAL_CERTIFICATES),
            ("authorizationProviders", "credentialProviders", STRUCTURAL_CREDENTIAL_PROVIDERS),
        ):
            entries = apim.get(collection) or []
            if not entries:
                continue
            rule = site.decide(structural) or {}
            verdict = rule.get("verdict", "gap")
            self._add(
                item_id=ids.item("shared", aspect),
                source={"assetId": None, "assetKind": aspect, "aspect": "reprovisioning"},
                kind=rule.get("answer", "choose"),
                verdict=verdict,
                proposal=rule.get("proposal"),
                rationale=rule.get("rationale", ""),
                options=_loss_options(verdict),
                evidence={"count": len(entries), "names": [entry.get("name") for entry in entries]},
            )

        networking = (self.inventory.get("service") or {}).get("networking") or {}
        requirement = networking.get("targetRequirement")
        if requirement:
            rule = REACHABILITY_BY_SUBNET.decide(
                structural, needsSubnet=bool(requirement.get("needsSubnet"))
            ) or {}
            self._add(
                item_id=ids.item("network", "reachability"),
                source={"assetId": None, "assetKind": "networking", "aspect": "backendReachability"},
                kind=rule.get("answer", "choose"),
                verdict=rule.get("verdict", "partial"),
                capability_id=rule.get("capabilityId", "network.update"),
                proposal=rule.get("proposal"),
                rationale=requirement.get("note", "") or rule.get("rationale", ""),
                options=_options_of(rule),
                evidence={"networking": networking},
                blocking=True,
            )

        # Decided here rather than in rules.json, and deliberately. That file is
        # the AI Gateway mapping, versioned with the capability catalog it names
        # in `targetCapabilities`: every rule in it is a claim about the target
        # that moves when the target does. This is not. "A failed read is unknown
        # rather than absent" holds whatever AI Gateway ever ships -- it is a
        # fact about this collection run, and about what may be concluded from
        # silence. It was the one rule in the file that answered to nothing in
        # the catalog, and the one whose `selects` path named no APIM object.
        failures = [
            entry for entry in (self.inventory.get("collection") or {}).get("coverage") or []
            if entry.get("status") == "failed"
        ]
        for failure in failures:
            self._add(
                item_id=ids.item("coverage", f"{failure['collection']}/{failure['scope']}"),
                source={"assetId": None, "assetKind": "coverageGap", "aspect": failure["collection"]},
                kind="supply",
                verdict="gap",
                rationale=(
                    "A control-plane read failed, so this is unknown rather than absent. "
                    "Unknown coverage cannot be accepted as an acceptable loss."
                ),
                options=[
                    _opt("re-collect", "Fix access and collect again."),
                    _opt("supply-facts", "State what is there."),
                ],
                evidence={"coverage": failure},
                blocking=True,
                cannot_accept=True,
            )

        # A deliberate skip is as unknown as a failed read, and was the one
        # kind of unknown nothing carried forward. `notCollected` is recorded
        # honestly in the inventory and the plan said nothing about it, so an
        # agent reading coverage for `failed` entries -- which is what SKILL.md
        # asked for -- reported "coverage is clean" over 132 unread operation
        # policies on a real instance.
        #
        # It is not the same question as a failed read, which is why it is not
        # the same item. This one can be accepted: the read was skipped by
        # choice and is one flag away from being made, so "I know, and I am
        # migrating without it" is an answer a failed read cannot give.
        skipped: dict[str, list[dict[str, Any]]] = {}
        for entry in (self.inventory.get("collection") or {}).get("coverage") or []:
            if entry.get("status") == "notCollected":
                skipped.setdefault(entry["collection"], []).append(entry)
        for collection, entries in sorted(skipped.items()):
            objects = sum(int(entry.get("count") or 0) for entry in entries)
            self._add(
                item_id=ids.item("coverage", f"notCollected/{collection}"),
                source={"assetId": None, "assetKind": "coverageGap", "aspect": collection},
                kind="choose",
                verdict="gap",
                proposal="re-collect",
                rationale=(
                    f"{objects} {collection} across {len(entries)} scope(s) were not read. The "
                    "skip is deliberate -- APIM has no bulk read for these, so collecting them "
                    "costs one round trip each -- and it is recorded rather than silent, but "
                    "nothing has been established about what they contain. Any policy among "
                    "them migrates as though it were not there."
                ),
                options=[
                    _opt("re-collect",
                         f"Run `collect --{_FLAG_FOR_COLLECTION.get(collection, collection)}` "
                         "and plan again, so the decision rests on what they actually say."),
                    _opt("accept-unexamined",
                         "Migrate without reading them, accepting that a policy among them is "
                         "neither carried across nor reported as lost."),
                ],
                evidence={"coverage": entries, "objects": objects},
                blocking=False,
            )

    def _loggers(self) -> list[dict[str, Any]]:
        """APIM's loggers, as the collector wrote them down."""
        return (self.inventory.get("apim") or {}).get("loggers") or []

    def _appinsights_components(self) -> list[str]:
        """Every Application Insights component an APIM logger names.

        The component and not the logger, because that is what the decision
        needs: `reuse-appinsights` means enabling the OTLP endpoint on a
        resource, so the question is which resource there is to enable it on.
        A logger's `resourceId` is the only place the inventory records one, and
        the segment is matched rather than the id merely being non-empty --
        `resourceId` is where an `azureEventHub` logger carries its namespace,
        and an Event Hub is not a component anything can be enabled on.
        """
        return sorted({
            logger["resourceId"] for logger in self._loggers()
            if _APPINSIGHTS_COMPONENT in str(logger.get("resourceId") or "").lower()
        })

    def _reports_to_appinsights(self) -> bool:
        """Whether there is an Application Insights resource here to reuse at all.

        Wider than naming a component, deliberately: an `applicationInsights`
        logger identifies its resource by an instrumentation key or a connection
        string as often as by a resource id, and both are named values this tool
        will not read. The resource exists and the operator can name it, so
        reusing it is a choice they can take even though the plan cannot fill
        the id in for them.

        What the live shape that moved this had was neither -- one `azureMonitor`
        logger with `resourceId: null`, which reports through the service's
        diagnostic settings and so names no Application Insights at all. Reading
        that as a resource to reuse is how a plan comes to propose enabling an
        endpoint on something that does not exist.
        """
        return bool(self._appinsights_components()) or any(
            str(logger.get("loggerType") or "").lower() == "applicationinsights"
            for logger in self._loggers()
        )

    def _reports_telemetry(self) -> bool:
        """Whether anything here was reporting telemetry that has to find a new home.

        Either signal is enough and neither implies the other: a logger is the
        service-wide sink, while an `emit-token-metric` policy is an API asking
        for dimensions on it. An instance can carry one without the other.

        Wider than `_reports_to_appinsights`, and a different question: this one
        asks whether the item is raised, that one asks what the item may offer.
        An `azureMonitor` logger reports telemetry the migration has to answer
        for, and offers nothing to reuse while doing it.
        """
        if any(
            str(logger.get("loggerType") or "").lower() in {"applicationinsights", "azuremonitor"}
            for logger in self._loggers()
        ):
            return True
        # Read from the source rather than from the items built so far: the item
        # this answers for is one of them, and asking about itself decided it
        # would not exist.
        return any(
            "emit-token-metric" in (element.get("name") or "")
            for document in (self.inventory.get("apim") or {}).get("policies") or []
            for element in document.get("elements") or []
        )

    def _manual_prerequisites(self) -> None:
        """Steps the tool cannot perform, surfaced before anything is executed."""
        assets = self.inventory.get("assets") or {}
        if any(item.get("capabilityId") == "key.create"
               and (item.get("target") or {}).get("objects") for item in self.items):
            self.prerequisites.append({
                "id": KEY_ACCESS_PREREQUISITE,
                "owner": "azure-administrator",
                "summary": "Stop before keys: have a gateway Owner confirm key-based access is enabled",
                "detail": (
                    "Key-based access is a gateway-wide setting, not a kind of API key. Under "
                    "the Phase 2 contract, properties.disableLocalAuth defaults to true on new "
                    "gateways; pre-Phase 2 gateways initialize to false. Only a gateway Owner "
                    "can enable or disable key-based access, with static-key risk acknowledgment "
                    "when enabling; Azure Policy can deny enablement. Stop before executing the "
                    "keys phase until the Owner confirms that the target permits key-based "
                    "access, then acknowledge prereq:key-based-access. If access is disabled or "
                    "policy forbids it, use entra-rbac instead and re-plan. The current "
                    "AIGateway API definition and pinned CLI do not expose disableLocalAuth, so "
                    "this tool cannot detect or change that setting. Do not invent a property "
                    "read, API version, or CLI flag. If no supported control can establish "
                    "the state, stop the key opt-in and use Entra. Acknowledgement records an "
                    "Owner confirmation, not a live check, and can become stale. While disabled, "
                    "key metadata GET and DELETE remain available, but authorized create, "
                    "update, regeneration, and listSecrets fail with 409 LocalAuthDisabled; "
                    "runtime key requests fail with 401. Metadata read-back does not prove "
                    "that keys work. Complete every configuration phase in order without skips."
                ),
            })
        providers = assets.get("modelProviders") or []
        if any((provider.get("auth") or {}).get("mode") == "managedIdentity" for provider in providers):
            identity = (self.inventory.get("service") or {}).get("identity") or {}
            reusing = bool(identity.get("userAssignedIdentities"))
            accounts = sorted({
                (provider.get("azure") or {}).get("accountResourceId")
                for provider in providers
                if (provider.get("auth") or {}).get("mode") == "managedIdentity"
                and (provider.get("azure") or {}).get("accountResourceId")
            })
            self.prerequisites.append({
                "id": "prereq:foundry-rbac",
                "owner": "azure-administrator",
                # The exact grant, so whoever runs it -- operator or agent -- runs
                # the one the plan specified rather than improvising a role name.
                # The principal only exists once the identity phase has run.
                "commands": [
                    {
                        "command": (
                            "az role assignment create --role 'Foundry User' "
                            "--assignee-object-id <gateway-principal-id> "
                            "--assignee-principal-type ServicePrincipal "
                            f"--scope {account}"
                        ),
                        "roleDefinitionId": "53ca6127-db72-4b80-b1b0-d745d6d5456d",
                        "scope": account,
                        "principalFrom": (
                            "az aigateway show ... --query identity.principalId -o tsv, "
                            "after the identity phase"
                        ),
                    }
                    for account in accounts
                ],
                "summary": "Grant the gateway identity data-plane access on each Foundry account",
                "detail": (
                    "A provider using ManagedIdentity needs a role assignment on the backend account, "
                    "and role assignments are outside the gateway resource provider. "
                    + (
                        "If the plan reuses the source's user-assigned identity, its existing grants "
                        "already cover this and nothing new is needed."
                        if reusing else
                        "The target's system-assigned identity is a new principal, so the source's "
                        "existing grants do not apply to it."
                    )
                ),
            })
        settled = self._settled_value(_TELEMETRY_ITEM)
        reuse_possible = self._reports_to_appinsights()
        # Some of the destinations create or touch an Application Insights
        # resource and the rest do not. Which is which is mapping knowledge, so
        # the rule says it; until the item is settled nothing is ruled out and
        # the administrator still has to know. An unsettled plan asks.
        #
        # Decided with the same reading the item was built from. Asked without
        # it, every predicate is tested against nothing, and the rule that
        # answers is the one for a source reporting to no Application Insights
        # -- so an instance that has one would be told its prerequisite
        # withdraws on `reuse-appinsights`, the one answer that needs it most.
        telemetry_rule = STRUCTURAL_TELEMETRY.decide(
            self.caps.structural_rules(), reportsToAppInsights=reuse_possible,
        ) or {}
        needs_endpoint = telemetry_rule.get("prerequisiteWhen")
        if self._reports_telemetry() and (
            settled is None or not needs_endpoint or settled in needs_endpoint
        ):
            self.prerequisites.append({
                "id": "prereq:appinsights-otlp",
                "owner": "azure-administrator",
                # This was an empty list, which read as "nothing to run here"
                # and sent every operator to the portal -- or, more often, to
                # settling telemetry on `gateway-metrics-only` because the
                # endpoint could not be had. It is an ARM property. Enabling it
                # provisions the managed Azure Monitor workspace, data
                # collection endpoint and rule, and fills in the three OTLP
                # endpoints; the second command reads back the one the
                # telemetry decision needs.
                "commands": [
                    {
                        "command": (
                            "az rest --method patch --url "
                            "'https://management.azure.com<app-insights-resource-id>"
                            "?api-version=2020-02-02-preview' "
                            "--headers 'Content-Type=application/json' "
                            "--body '{\"properties\": "
                            "{\"AzureMonitorWorkspaceIngestionMode\": \"Enabled\"}}'"
                        ),
                        "changes": (
                            "Turns on OTLP ingestion for this Application Insights resource and "
                            "creates the managed workspace, collection endpoint and rule behind "
                            "it. Other workloads reporting to the resource are unaffected."
                        ),
                    },
                    {
                        "command": (
                            "az rest --method get --url "
                            "'https://management.azure.com<app-insights-resource-id>"
                            "?api-version=2020-02-02-preview' "
                            "--query properties.OTLPMetricsEndpoint -o tsv"
                        ),
                        "changes": (
                            "Reads nothing but the endpoint. This is the value the telemetry "
                            "item is settled with."
                        ),
                    },
                ],
                # Creating one is also what an unsettled item asks for when the
                # source reports to no Application Insights: there is no
                # resource to enable the endpoint on, and naming one anyway
                # sends the administrator looking for it.
                "summary": (
                    "Create an Application Insights resource with the OTLP endpoint enabled"
                    if settled == "new-appinsights" or not reuse_possible else
                    "Enable the OTLP endpoint on the Application Insights resource APIM reports to"
                ),
                # The one fact that makes this mapping possible, and it is in
                # neither product's inventory: APIM emits to Application
                # Insights, the gateway exports OpenTelemetry, and the only
                # surface the two share is App Insights' own OTLP endpoint.
                "detail": (
                    "APIM sends telemetry to Azure Application Insights; AI Gateway sends it "
                    "through an OpenTelemetry exporter. The only surface both support is the OTLP "
                    "endpoint on the Application Insights resource, which is off until someone "
                    "turns it on. Enable it on the existing resource, or create one with it "
                    "enabled, then settle the telemetry item on an OpenTelemetry exporter pointed "
                    "at it. Without that endpoint there is no path at all, and the gateway's own "
                    "metrics are the only telemetry the migration produces. "
                    "The resource id is the Application Insights component's -- the APIM logger "
                    "names it when there is one to reuse, and `az monitor app-insights component "
                    "show --query id -o tsv` gives it for one you just created. A component with "
                    "OTLP off returns null for OTLPMetricsEndpoint, which says the feature is "
                    "unset rather than unavailable; it is absent from the portal blade and from "
                    "`component update`, but it is an ARM property. If your shell mangles the "
                    "inline JSON, write the body to a file and pass `--body @file`."
                ),
            })
        self.prerequisites.append({
            "id": "prereq:caller-rbac",
            "owner": "azure-administrator",
            "commands": [
                {
                    "command": (
                        "az role assignment create --role 'AI Gateway Models User' "
                        "--assignee-object-id <caller-object-id> "
                        "--assignee-principal-type <principal-type> "
                        "--scope <model-or-alias-resource-id>"
                    ),
                    "roleDefinitionId": "a6b68e3d-a1f0-4c60-8678-237c050cf4ea",
                    "note": (
                        "Use the caller's Entra object ID, not its application/client ID. "
                        "principal-type is User, Group, or ServicePrincipal (including managed "
                        "identities). Repeat only for the models or aliases this caller needs."
                    ),
                },
                {
                    "command": (
                        "az role assignment create --role 'AI Gateway Tools User' "
                        "--assignee-object-id <caller-object-id> "
                        "--assignee-principal-type <principal-type> "
                        "--scope <tool-server-resource-id>"
                    ),
                    "roleDefinitionId": "dce03f8d-857f-4e40-a90d-67770fa6ecd2",
                    "note": "Repeat only for the MCP tool servers this caller needs.",
                },
            ],
            "summary": "Supply caller identities and least-privilege model/tool scopes for Entra RBAC",
            "detail": (
                "Use Microsoft Entra ID for runtime callers. The default migration creates no "
                "API keys and works with gateway-wide key-based access disabled. Before caller cutover, "
                "supply each caller's Entra object ID, principal type, and required model/alias "
                "or tool-server resource IDs. APIM's shared credentials cannot identify their "
                "consumers; the operator must supply this mapping. Assign "
                "only those runtime roles and scopes, change the callers to Entra tokens, and "
                "verify allowed and denied runtime calls before acknowledging prereq:caller-rbac. "
                "If identities cannot be supplied yet, keep those callers on APIM; do not "
                "enable key-based access as a workaround. A management role "
                "such as Contributor does not imply runtime invocation access. Configuration "
                "phases can complete before this prerequisite is acknowledged; their completion "
                "does not establish caller cutover."
            ),
        })
        if assets.get("mcpServers"):
            if any(
                ((endpoint.get("credentials") or {}) or {}) for server in assets["mcpServers"]
                for endpoint in (server.get("upstream") or [])
            ):
                self.prerequisites.append({
                    "id": "prereq:mcp-oauth",
                    "owner": "operator",
                    "summary": "Complete OAuth authorization for tool-server sources interactively",
                    "detail": "`mcp authorize` returns a login link; completion is interactive and the "
                              "command's success does not prove the connection works.",
                })
        if requirement_needed := ((self.inventory.get("service") or {}).get("networking") or {}).get(
            "targetRequirement"
        ):
            self.prerequisites.append({
                "id": "prereq:subnet",
                "owner": "azure-administrator",
                "summary": "Provide a subnet the gateway can integrate with",
                "detail": requirement_needed.get("note", ""),
            })
        self.prerequisites.append({
            "id": "prereq:name-collision",
            "owner": "migrate-apim",
            "summary": "Preflight the target name against Microsoft.ApiManagement/service",
            "detail": "Several CLI commands dispatch by name without --ids, and in a migration the source "
                      "APIM and the target gateway plausibly share a name.",
        })

    # ------------------------------------------------------------- merge

    # ------------------------------------------------------- policy targets

    def _policy_target(
        self, rule: dict[str, Any], members: list[dict[str, Any]], *, item_id: str
    ) -> dict[str, Any]:
        """Shape the objects a policy item is applied from.

        Two shapes, because the gateway holds policy in two places: on a model
        registration, and as one baseline on the default workspace. Telemetry is
        neither -- where it reports is its own decision, on its own item. Nor is
        a target the gateway reaches some other way than by writing a policy:
        `validate-jwt` becomes Entra auth and data-plane RBAC, which is a
        decision about how callers authenticate and not an object this item
        applies. Shaped as a baseline it produced one with no settings on it --
        so it read as an object the plan could not finish configuring, and
        preflight stopped a migration over a policy whose item was only ever a
        decision.
        """
        target_type = rule.get("target")
        if not target_type or rule["verdict"] == "gap":
            return {}
        capability_id = rule.get("capabilityId")
        if capability_id == "model.policy":
            objects = self._per_model_objects(target_type, members)
        elif target_type in _POLICY_FIELDS:
            objects = self._baseline_object(target_type, members)
        else:
            objects = []
        return _objects_or_none(capability_id, objects)

    def _telemetry_objects(self, item_id: str) -> list[dict[str, Any]]:
        """An exporter, once the operator has named the resource and its endpoint.

        Two things have to be settled and only one of them is a choice: which
        Application Insights resource gateway telemetry reports to, and the OTLP
        endpoint it exposes once an administrator has enabled it. Neither is in
        APIM -- its logger records a sink the gateway cannot consume -- so there
        is nothing to build until the decision carries the endpoint itself.
        """
        decision = self._settled(item_id) or {}
        kind = decision.get("kind")
        settings = decision.get("applicationInsights") or decision.get("openTelemetry") or {}
        if kind not in {"ApplicationInsights", "OpenTelemetry"} or not settings:
            return []
        return [{
            "name": decision.get("name") or "appinsights",
            "kind": kind,
            "settings": settings,
            "payloadCapture": decision.get("payloadCapture"),
        }]

    def _per_model_objects(
        self, target_type: str, members: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """One object per model the source policy covers.

        A token limit in APIM sits on an API, a product or the service; in the
        gateway it sits on a model registration. So the scope has to be expanded
        into the registrations this plan creates, and each gets its own object:
        one object is one `model policy set`.

        Batching is by counter key, so a batch can hold two limits with
        different ceilings. Shaping only `members[0]` -- as this did -- applied
        the first API's ceiling and silently dropped the rest.
        """
        objects: list[dict[str, Any]] = []
        carried = any(self._registrations_of(member.get("assetId")) for member in members)
        for member in members:
            settings = _policy_settings(target_type, member)
            registrations = self._registrations_of(member.get("assetId"))
            scope = {"level": member.get("scope"), "name": member.get("scopeName")}
            if not registrations:
                if carried and member.get("governedAt") not in {"api", "operation"}:
                    # Inherited from a wider scope that another member does
                    # carry. A gateway-wide token limit governs the MCP APIs
                    # too, and a tool server registers no model: reporting that
                    # as a policy with nowhere to go would block a migration
                    # over a scope the limit was never going to land on.
                    #
                    # A policy the asset's own API asked for is not that. It
                    # was authored for this one thing, and this one thing
                    # cannot carry it -- a loss, and said below. Asked of where
                    # the element is written, a fragment the API includes
                    # itself read as something wider and the loss went
                    # unreported, so extracting a policy into a fragment hid
                    # what writing it inline would have surfaced.
                    continue
                # Nothing anywhere to attach it to. Recorded as an object that
                # cannot be applied rather than dropped, so the item still says
                # the policy existed and what became of it.
                objects.append({
                    "type": target_type, "settings": settings, "scope": scope,
                    "configurationComplete": False,
                    "incompleteReason": (
                        f"No model registration in this plan falls under {scope['level']} "
                        f"{scope['name']!r}, so there is nothing to carry the policy."
                    ),
                    "fullConfigurationAt": {
                        "policyId": member.get("policyId"), "path": member.get("path")},
                })
                continue
            unmapped = _unmapped_attributes(target_type, member)
            for registration in registrations:
                objects.append({
                    "type": target_type,
                    "modelName": registration["modelName"],
                    "providerName": registration["providerName"],
                    "settings": settings,
                    "scope": scope,
                    "configurationComplete": bool(settings),
                    "unmappedAttributes": unmapped,
                    "fullConfigurationAt": {
                        "policyId": member.get("policyId"), "path": member.get("path")},
                })
        return objects

    def _baseline_object(
        self, target_type: str, members: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """The one gateway-wide baseline several source policies have to become.

        `az aigateway policy set-*` writes the default workspace, of which there
        is one. Three APIs rate-limited separately in APIM cannot each keep
        their own, so the strictest is proposed -- never more permissive than
        anything the source enforced -- and every variant is recorded on the
        object. Picking `members[0]` quietly made the first API's limit the
        gateway's, which is as likely to be the loosest as the tightest.
        """
        if not members:
            return []
        shaped = [(member, _policy_settings(target_type, member)) for member in members]
        strictest, settings = min(shaped, key=lambda pair: _strictness(target_type, pair[1]))
        ranges: list[str] = []
        unconvertible: list[str] = []
        if target_type in _POLICY_NEEDS_CHILDREN:
            ranges, unconvertible = self._address_ranges(strictest)
        if ranges:
            settings = {**settings, "ranges": ranges}
        variants = [
            {
                "scope": {"level": member.get("scope"), "name": member.get("scopeName")},
                "settings": member_settings,
                "policyId": member.get("policyId"),
            }
            for member, member_settings in shaped
        ]
        complete = bool(settings) and (target_type not in _POLICY_NEEDS_CHILDREN or bool(ranges))
        obj = {
            "type": target_type,
            "settings": settings,
            "configurationComplete": complete,
            "scope": {"level": "gateway", "name": "default"},
            "unmappedAttributes": _unmapped_attributes(target_type, strictest),
            "fullConfigurationAt": {
                "policyId": strictest.get("policyId"), "path": strictest.get("path")},
        }
        if unconvertible:
            # Named, not dropped: an address the target cannot express is a hole
            # in a filter, and a filter with a hole reads as a filter.
            obj["unconvertibleAddresses"] = unconvertible
            obj["configurationComplete"] = complete = False
            obj["incompleteReason"] = (
                "These addresses are not expressible as CIDR, which is all the target takes: "
                + ", ".join(unconvertible)
            )
        elif not complete and target_type in _POLICY_NEEDS_CHILDREN:
            obj["incompleteReason"] = (
                f"`{strictest.get('element')}` keeps its addresses in child elements and none were "
                "collected, so the baseline would be written with no ranges in it."
            )
        if len({json.dumps(v["settings"], sort_keys=True) for v in variants}) > 1:
            # Said on the object, because this is the one place the collapse is
            # visible: by the time it is a command it looks like one policy.
            obj["collapsedFrom"] = variants
            obj["collapseNote"] = (
                f"{len(variants)} source policies at different scopes become one gateway-wide "
                "baseline. The strictest is proposed; the others are recorded here."
            )
        return [obj]

    def _registrations_of(self, asset_id: str | None) -> list[dict[str, Any]]:
        """The model registrations this plan creates for one source API.

        Matched on the asset, which the member now carries, rather than
        re-derived from a scope level and a bare name. The derivation could not
        answer for a fragment or an operation at all, and answered for an API
        by its unqualified name -- so `finance/shared` and `hr/shared` were one
        API to it, and a limit on either reached the models of both.
        """
        out: list[dict[str, Any]] = []
        for item in self.items:
            if item.get("capabilityId") != "model.create":
                continue
            if (item.get("source") or {}).get("assetId") != asset_id:
                continue
            for obj in (item.get("target") or {}).get("objects") or []:
                if obj.get("name"):
                    out.append({"modelName": obj["name"], "providerName": obj.get("providerName")})
        return out

    def _address_ranges(self, member: dict[str, Any]) -> tuple[list[str], list[str]]:
        """The ip-filter's addresses, as CIDR, and whatever would not convert.

        The walker records children as elements of their own, so the addresses
        are in the inventory under the parent's path rather than on its
        attributes. They need translating as well as finding: APIM writes an
        arbitrary `from`-`to` range and the gateway takes CIDR only, which it
        says by rejecting the write -- *"ipFilter.cidrRanges entries must be
        valid CIDR ranges"*. An arbitrary range is not one CIDR block but a set
        of them, so each is expanded into the exact cover; 192.0.2.1-192.0.2.254
        is fourteen blocks and no addresses more or fewer than the source let
        through.
        """
        document = next(
            (doc for doc in (self.inventory.get("apim") or {}).get("policies") or []
             if doc.get("id") == member.get("policyId")), None
        )
        if not document:
            return [], []
        prefix = f"{member.get('path')}/"
        ranges: list[str] = []
        unconvertible: list[str] = []
        for element in document.get("elements") or []:
            if not (element.get("path") or "").startswith(prefix):
                continue
            attributes = element.get("attributes") or {}
            if element.get("name") == "address-range":
                start, end = attributes.get("from"), attributes.get("to")
                if not start or not end:
                    continue
                blocks = _cidr_cover(start, end)
                (ranges if blocks else unconvertible).extend(blocks or [f"{start}-{end}"])
            elif element.get("name") == "address" and element.get("text"):
                blocks = _cidr_cover(element["text"], element["text"])
                (ranges if blocks else unconvertible).extend(
                    blocks or [str(element["text"])])
        return ranges, unconvertible

    def _mark_by_hand(self, items: list[dict[str, Any]]) -> None:
        """Say which settled work `apply` will leave for the operator.

        The third answer to "can this be migrated", after "the target cannot"
        and "the installed CLI cannot": the gateway can, the CLI can, and this
        tool has no builder. Unsaid, such an item is settled, approved and
        counted as ready to execute, and the only signal is a phase that runs
        no steps -- which reads as a phase with nothing in it.

        Run after the merge, because a decision settled in a previous
        generation is what turns an item into work that would be applied.
        """
        from .apply import AUTHORED_HERE, PHASE_FOR_CAPABILITY, unperformable_phase

        for item in items:
            capability_id = item.get("capabilityId") or ""
            if capability_id not in PHASE_FOR_CAPABILITY or capability_id in AUTHORED_HERE:
                continue
            capability = self.caps.capability(capability_id)
            command = f"az aigateway {' '.join(capability.command)}" if capability else None
            phase = unperformable_phase(item)
            if not phase:
                # Still unsettled. Which way it is settled does not change who
                # applies it, and that belongs in front of the operator while
                # they are choosing between semantics for it.
                if item.get("status") in {NEEDS_DECISION, STALE}:
                    item["rationale"] = (
                        (f"{item['rationale']} " if item.get("rationale") else "")
                        + "However this is settled, `apply` has no builder for "
                        f"`{capability_id}`: the work stays with the operator."
                    )
                continue
            item["appliedByHand"] = {
                "phase": phase,
                "command": command,
                "reason": "migrate-apim has no builder for this capability.",
            }
            item["rationale"] = (
                (f"{item['rationale']} " if item.get("rationale") else "")
                + "This tool cannot author it: the gateway supports the mapping and "
                + (f"`{command}` exists" if command else "the installed CLI exposes it")
                + f", but `apply` has no builder, so the {phase} phase will run no step for it "
                "and the operator applies it themselves."
            )

    def _check_supplied(self, items: list[dict[str, Any]]) -> None:
        """A decision that commits to work the answer does not carry the facts for.

        `compensate` on a metrics policy means "send them somewhere else", and
        nowhere in APIM says where: its own sink is a logger on the service, not
        part of the policy. Settled and left at that, the exporter is simply
        never created and the phase reports nothing amiss.
        """
        for item in items:
            if item["id"] != _TELEMETRY_ITEM:
                continue
            if item.get("status") not in {READY, ADAPTED}:
                continue
            if (item.get("target") or {}).get("objects"):
                continue
            decision = item.get("decision")
            value = decision.get("value") if isinstance(decision, dict) else decision
            # The two answers that build an exporter, whichever of them the item
            # offered. Not `prerequisiteWhen`, which answers a neighbouring
            # question -- what the administrator still has to do -- and narrows
            # when `reuse-appinsights` is withdrawn: a decision settled on an
            # answer the item no longer offers still commits to an exporter, and
            # is exactly the one that should be told it carries no endpoint.
            if value not in {"reuse-appinsights", "new-appinsights"}:
                continue
            item["needsFact"] = {
                "what": "where the exporter sends",
                # The field names are the service's own, from the validation it
                # answers a wrong one with. A decision shaped to anything else
                # reaches the phase and fails there. The OTLP kind is named
                # first because it is the only one an APIM logger can reach:
                # see prereq:appinsights-otlp.
                "how": (
                    'Set `decision` to {"kind": "OpenTelemetry", "openTelemetry": '
                    '{"metricsEndpoint": "..."}}, with at least one of metricsEndpoint, '
                    "logsEndpoint or tracesEndpoint. To keep reporting into the Application "
                    "Insights resource APIM used, that endpoint is its OTLP endpoint, which has "
                    "to be enabled on the resource first. A direct "
                    '{"kind": "ApplicationInsights", "applicationInsights": {"connectionString": '
                    '"..."}} exporter is accepted by the command but carries nothing across from '
                    "APIM. Any credential is read at apply time, passed as a file, and never "
                    "stored in the plan."
                ),
            }
            item["rationale"] = (
                f"{item['rationale']} Settled as `compensate`, but no destination was given, so "
                "no exporter is created. The decision has to carry one."
            )

    def _note_unmapped(self, items: list[dict[str, Any]]) -> None:
        """Put what will not travel in front of whoever settles the item.

        It is recorded on the object and named again by the step that applies
        it, which is after every decision has been made. An hourly token quota
        that the target has no field for is worth knowing while the item is
        still a question.
        """
        for item in items:
            dropped = sorted({
                name
                for obj in (item.get("target") or {}).get("objects") or []
                for name in (obj.get("unmappedAttributes") or {})
            })
            if not dropped:
                continue
            item["unmappedAttributes"] = dropped
            item["rationale"] = (
                f"{item['rationale']} The source also sets {', '.join(dropped)}, which the target "
                "has no field for: applying this carries the rest and leaves those behind."
            )

    def _check_buildable(self, items: list[dict[str, Any]]) -> None:
        """Flag target objects that no command could be built from.

        A missing required field used to travel all the way to the phase that
        runs it, where the only signal was a refusal to build. The plan is where
        it can still be answered, so it is reported here, on the item that is
        short of it.
        """
        for item in items:
            fields = _REQUIRED_FIELDS.get(item.get("capabilityId") or "")
            objects = (item.get("target") or {}).get("objects") or []
            if not fields or not objects:
                continue
            missing = sorted({
                flag
                for flag, key in fields.items()
                for obj in objects
                if isinstance(obj, dict) and not _supplied(obj.get(key))
            })
            if missing:
                item["unbuildable"] = {
                    "capabilityId": item["capabilityId"],
                    "missing": missing,
                    "note": (
                        f"`az aigateway {item['capabilityId'].split('.')[0]} create` requires "
                        f"{', '.join('--' + flag for flag in missing)}, and the inventory supplied "
                        "no value for it. Re-collect against the source, or settle the item that "
                        "establishes it."
                    ),
                }

    def _check_produces(self, items: list[dict[str, Any]]) -> None:
        """Flag an asset that is settled for migration and yet creates nothing.

        Settling an item reads as disposing of it, so an asset whose every
        decision is made and whose target is empty looks handled while being
        silently dropped. Assets that deliberately create nothing -- retained,
        blocked, or an accepted loss -- are the expected case and are left
        alone.
        """
        by_asset: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            asset_id = (item.get("source") or {}).get("assetId")
            if asset_id:
                by_asset.setdefault(asset_id, []).append(item)

        for asset_id, group in by_asset.items():
            kinds = {(item.get("source") or {}).get("assetKind") for item in group}
            if not kinds & {"modelApi", "mcpServer"}:
                continue
            settled = [item for item in group if item.get("status") in {ADAPTED, READY}]
            if not settled or len(settled) != len(group):
                continue
            if any(_retains(item) for item in group):
                continue
            if any((item.get("target") or {}).get("objects") for item in group):
                continue
            settled[0]["plannerGap"] = (
                f"Every item for {asset_id} is settled on migrating it, but the plan creates no "
                "object for it, so running every phase would leave it unmigrated. Either the "
                "decision carries facts the planner does not build from, or the asset should be "
                "settled as `retain-in-apim`."
            )

    def _merge_with_previous(
        self, items: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        prior = {item["id"]: item for item in (self.previous.get("items") or [])}
        merged: list[dict[str, Any]] = []
        current_ids = {item["id"] for item in items}
        for item in items:
            item["shapeDigest"] = _shape_digest(item)
            item["memberDigests"] = _member_digests(item)
            before = prior.get(item["id"])
            if not before or before.get("status") not in {ADAPTED, STALE}:
                merged.append(item)
                continue
            # Preserve a settled decision unless the facts it rested on moved.
            changed = [
                key for key, value in (before.get("memberDigests") or {}).items()
                if key in item["memberDigests"] and item["memberDigests"][key] != value
            ]
            shape_changed = before.get("shapeDigest") != item["shapeDigest"]
            # A settled decision that shares no member with the item it was
            # settled against rested on facts none of which are still here, so
            # `changed` finds nothing to compare and the decision would carry
            # forward untouched. It is also what a change to how members are
            # identified looks like -- this one gained the route an element
            # arrives by, and a plan settled before that has keys none of these
            # match -- and in both cases the honest answer is to ask again.
            replaced = bool(before.get("memberDigests")) and not (
                set(before["memberDigests"]) & set(item["memberDigests"])
            )
            item["decision"] = before.get("decision")
            item["decidedAt"] = before.get("decidedAt")
            # Recorded by the generator, not by whoever adapts the item: adapting
            # means setting `status` and `decision`, nothing more.
            item["decidedAgainst"] = {
                "shape": before.get("shapeDigest"),
                "members": before.get("memberDigests") or {},
            }
            decision = before.get("decision")
            cel = (decision.get("value") if isinstance(decision, dict) else decision) == TRANSLATE_TO_CEL
            still_stale = cel and before.get("status") == STALE
            if changed or shape_changed or replaced or still_stale:
                item["status"] = STALE
                item["staleReason"] = (
                    "The options for this item changed." if shape_changed
                    else f"Source facts changed for: {', '.join(sorted(changed))}." if changed
                    else before["staleReason"] if still_stale and before.get("staleReason")
                    else "Nothing this decision was settled against is still here: every source "
                         "it covered has been replaced, or is now identified differently."
                )
            else:
                item["status"] = ADAPTED
                new_members = sorted(set(item["memberDigests"]) - set(before.get("memberDigests") or {}))
                if new_members:
                    # Joining a settled batch inherits its decision; flag, do not re-open.
                    item["newMembers"] = new_members
            merged.append(item)

        orphaned = [
            {
                "id": item["id"],
                "kind": item.get("kind"),
                "assetId": (item.get("source") or {}).get("assetId"),
                "aspect": (item.get("source") or {}).get("aspect"),
                "decision": item.get("decision"),
                "note": (
                    "This decision was settled against an item that no longer exists -- usually "
                    "because the mapping rules changed its shape. Re-apply it to the item that "
                    "replaced it, or confirm it is no longer needed."
                ),
            }
            for item in (self.previous.get("items") or [])
            if item.get("status") in {ADAPTED, STALE} and item["id"] not in current_ids
        ]
        # Carry forward anything a previous run already flagged and nobody resolved.
        for entry in self.previous.get("orphanedDecisions") or []:
            if entry["id"] not in current_ids and entry["id"] not in {o["id"] for o in orphaned}:
                orphaned.append(entry)
        return merged, orphaned


# ---------------------------------------------------------------- helpers


# Which object field supplies each flag the catalogue marks required. This
# mirrors the builders in apply.py so that an object which cannot be built
# surfaces while the plan is being adapted rather than when the phase runs --
# the difference between a question the operator can still answer and a stalled
# migration. test_plan asserts the two tables stay in step.
_REQUIRED_FIELDS: dict[str, dict[str, str]] = {
    "gateway.create": {"location": "location"},
    "provider.create": {"kind": "kind"},
    "model.create": {
        "deployment-config": "deploymentConfig",
        "api-format": "apiFormat",
        "supported-endpoints": "supportedEndpoints",
    },
    "alias.create": {"routing-name": "routingName", "backend-model": "backendModels"},
    "mcp.create": {"endpoints": "endpoints"},
}


def _supplied(value: Any) -> bool:
    """Whether a field carries something a command could actually send."""
    if value is None or isinstance(value, bool):
        return value is True
    if isinstance(value, (str, list, dict)):
        return bool(value)
    return True


# Settling on one of these is settling on building nothing: the workload stays
# where it is, stops here, or the loss is taken. `kind == "accept-loss"` used to
# stand in for the last three, which read the label the rule happened to carry
# rather than the answer somebody gave -- and the label is now `choose`, which
# says nothing about what was chosen.
_CREATES_NOTHING = {"retain-in-apim", "block", "accept", "accept-loss", "compensate"}


def _retains(item: dict[str, Any]) -> bool:
    """Whether this item's outcome is deliberately to create nothing."""
    decision = item.get("decision")
    value = decision.get("value") if isinstance(decision, dict) else decision
    return value in _CREATES_NOTHING


def routing_aliases(items: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    return {
        item["source"]["assetId"]: item["target"]["objects"]
        for item in items
        if (item.get("source") or {}).get("aspect") == "aliasNames"
        and (item.get("target") or {}).get("objects")
    }


def alias_condition(value: Any) -> str:
    """Check the wrapper, not the CEL grammar or its result type."""
    if isinstance(value, str):
        value = value.strip()
        if ("\0" not in value and value.startswith("@cel(") and value.endswith(")")
                and value[5:-1].strip()):
            return value
    raise ValueError("when must be a non-empty @cel(...) expression")


def _full_routing_expression(record: dict[str, Any]) -> bool:
    return bool(record.get("source") and not record.get("truncated")
                and not record.get("containsLiteralSecret"))


def routing_backend_key(alias: dict[str, Any], backend: dict[str, Any]) -> tuple[str, str, str]:
    return (alias["routingName"], backend["providerName"], backend["modelName"])


def routing_conditions(
    decision: Any, evidence: dict[str, Any], aliases: list[dict[str, Any]],
) -> dict[tuple[str, str, str], str | None]:
    if not isinstance(decision, dict) or not aliases:
        raise ValueError("supply a proposal for the planned alias backends")
    for field in ("assumptions", "overlapAndFallthrough"):
        text = decision.get(field)
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"supply {field} as non-empty text")

    source = evidence.get("source") or {}
    selections = source.get("selections") or []
    expression_ids = {ref for selection in selections for ref in selection["expressionIds"]}
    expression_ids.update(
        ref for selection in selections for choice in selection["choices"]
        for branch in choice["branches"] for ref in branch["expressionIds"]
    )
    if not expression_ids or expression_ids != {
        record["id"] for record in source.get("expressions") or []
        if _full_routing_expression(record)
    }:
        raise ValueError("the inventory does not contain all routing expressions in full")
    refs = decision.get("sourceExpressionIds")
    if (not isinstance(refs, list) or not all(isinstance(ref, str) for ref in refs)
            or sorted(refs) != sorted(expression_ids)):
        raise ValueError("sourceExpressionIds must list each current routing expression exactly once")

    keys = [routing_backend_key(alias, backend) for alias in aliases
            for backend in alias["backendModels"]]
    expected = set(keys)
    if len(expected) != len(keys):
        raise ValueError("the planned alias backend identities are not unique")
    entries = decision.get("conditions")
    if not isinstance(entries, list):
        raise ValueError("supply a conditions list")
    conditions: dict[tuple[str, str, str], str | None] = {}
    for entry in entries:
        if (not isinstance(entry, dict)
                or not all(isinstance(entry.get(field), str)
                           for field in ("routingName", "providerName", "modelName"))
                or "when" not in entry):
            raise ValueError("each condition needs routingName, providerName, modelName and when")
        key = routing_backend_key(entry, entry)
        if key not in expected or key in conditions:
            raise ValueError(f"unknown or duplicate alias backend: {key}")
        conditions[key] = alias_condition(entry["when"]) if entry["when"] is not None else None
    if conditions.keys() != expected or not any(conditions.values()):
        raise ValueError("cover every alias backend explicitly and condition at least one")
    return conditions


def _backend_id(model: dict[str, Any]) -> str:
    """The backend this API routes to, which identifies its provider asset."""
    for target in (model.get("routing") or {}).get("targets") or []:
        if target.get("backendId"):
            return str(target["backendId"])
    return ""


def _provider_name(model: dict[str, Any]) -> str | None:
    """The CLI name of the provider a model registers under.

    Derived from the backend the API routes to, which is the same slug the
    provider item registers itself under.
    """
    for target in (model.get("routing") or {}).get("targets") or []:
        if target.get("backendId"):
            return _slug(target["backendId"])
    return None


def _api_format(endpoints: list[str]) -> str | None:
    """The target's apiFormat for a set of published routes.

    The enum is AnthropicMessages, OpenAIChatCompletions and ResponsesApi only,
    while a live gateway serves `/openai/v1/embeddings` too. So an embeddings-only
    model takes the OpenAI format with its route carried in supportedEndpoints;
    the routes are declared, the format is the closest the enum allows.
    """
    joined = " ".join(endpoints or [])
    if "/v1/messages" in joined:
        return "AnthropicMessages"
    if "chat/completions" in joined or "embeddings" in joined:
        return "OpenAIChatCompletions"
    if "/responses" in joined:
        return "ResponsesApi"
    return None


def _opt(value: str, consequence: str) -> dict[str, str]:
    return {"value": value, "consequence": consequence}


def _options_of(rule: dict[str, Any],
                composed: dict[str, str] | None = None) -> list[dict[str, str]]:
    """A rule's options, in either of the two shapes rules.json uses.

    A bare string is the choice with nothing said about it; the object form
    carries what choosing it costs. Both reach the plan as {value, consequence},
    so a rule can gain a consequence later without the reader changing.

    `composed` carries the costs that are this asset's own numbers -- how many
    operations stay behind, which dialect the callers move to. Those sites used
    to write the whole list, so the vocabulary in the file was never read and
    editing it changed nothing; the choices are the rule's either way, and only
    the sentence is built where the inventory is.
    """
    options = []
    for option in rule.get("options") or []:
        value = option["value"] if isinstance(option, dict) else option
        if not value:
            continue
        consequence = (composed or {}).get(value)
        if consequence is None:
            consequence = option.get("consequence", "") if isinstance(option, dict) else ""
        options.append(_opt(value, consequence))
    return options


def _served_routes(models: dict[str, Any]) -> set[str] | None:
    """The routes the models behind this API declare they can serve.

    `None` when no resolved model carries `inferenceRoutes` at all: not having
    looked is not the same as having looked and found none, and the second
    reading is the only one allowed to narrow what moves.
    """
    read = [
        entry.get("inferenceRoutes")
        for entry in (models.get("resolved") or [])
        if isinstance(entry, dict) and entry.get("inferenceRoutes") is not None
    ]
    if not read:
        return None
    return {str(route) for routes in read for route in (routes or [])}


def _surface_against_models(surface: dict[str, Any],
                            served: set[str] | None) -> dict[str, Any]:
    """Move publishable groups that no model behind the API serves to the other side.

    A route the target publishes is half the question; a deployment behind
    *this* API still has to serve it. The sample migration is the case: APIM
    publishes an embeddings operation, `/openai/v1/embeddings` is a publishable
    route, and the one deployment is `gpt-5-mini`, which declares chat
    completions and responses. Counted on the route alone the operator was told
    one operation stayed on APIM when two did, and the embeddings callers would
    have found out at cutover.

    The inventory keeps APIM's own reading -- this narrows the plan's copy,
    where the verdict belongs, and marks each entry with the reason it did not
    move so the two causes stay distinguishable.
    """
    publishable = list(surface.get("publishable") or [])
    if served is None or not publishable:
        return surface
    kept = [entry for entry in publishable if entry.get("route") in served]
    unserved = [
        dict(entry, publishable=False, reason="noModelServes")
        for entry in publishable if entry.get("route") not in served
    ]
    if not unserved:
        return surface
    left_behind = [
        dict(entry, reason=entry.get("reason", "noTargetRoute"))
        for entry in (surface.get("unpublishable") or [])
    ] + unserved
    return {
        **surface,
        "publishable": kept,
        "unpublishable": left_behind,
        "publishableCount": sum(entry.get("count", 0) for entry in kept),
        "unpublishableCount": sum(entry.get("count", 0) for entry in left_behind),
        "servedRoutes": sorted(served),
    }


def _left_behind_reasons(surface: dict[str, Any]) -> str:
    """Why each left-behind group stays, grouped by the reason it stays."""
    sentences = []
    for reason, lead in (("noTargetRoute", "No target for"),
                         ("noModelServes", "No model behind this API serves")):
        groups = [
            f"{entry['group']} x{entry['count']}"
            for entry in (surface.get("unpublishable") or [])
            if entry.get("reason", "noTargetRoute") == reason
        ]
        if groups:
            sentences.append(f"{lead}: {', '.join(groups)}.")
    return " ".join(sentences)


def _loss_options(verdict: str) -> list[dict[str, str]]:
    if verdict != "gap":
        return []
    return [
        _opt("accept", "Migrate without it and accept the reduced posture."),
        _opt("compensate", "Replace it with a different control on the target."),
        _opt("retain-in-apim", "Keep this workload on APIM."),
        _opt("block", "Stop the migration until resolved."),
    ]


def _slug(value: str) -> str:
    return value.split(":", 1)[-1].replace("/", "-")


def _custom_auth(auth: dict[str, Any]) -> dict[str, Any] | None:
    """Custom provider authentication, or None where the target has no field.

    Returning an ApiKey for every mode published a null key under a header
    name nothing read: an mTLS backend registered as an api-key provider with
    no api key, under verdict `native`. An object the plan omits is incomplete
    and reads as incomplete; one it invents reads as configuration.

    The same holds for a credential this tool could not compose or could not
    read. An `Authorization: Bearer ...` header registered as `api-key` without
    its scheme, and an upstream nobody established a credential for registered
    as an api-key provider with no key, are both inventions -- and the second is
    the worse of the two, because there is no evidence behind it at all.

    `none` returns None for a different reason: not a refusal to invent, but
    nothing to state. The upstream is called unauthenticated, so an absent
    authentication object is the configuration rather than an omission, and no
    rule raises a gap for it.
    """
    mode = auth.get("mode")
    if mode in UNREGISTRABLE_PROVIDER_AUTH or mode in UNCREDENTIALED_PROVIDER_AUTH:
        return None
    refs = auth.get("secretRefs") or []
    header = ((auth.get("parameters") or {}).get("header") or ["api-key"])[0]
    return {
        "kind": "ApiKey",
        "apiKey": {"headerName": header, "value": secret_ref(refs[0]) if refs else None},
    }


# The marker the planner writes where a tool server's OpenAPI contract goes,
# declared here because this is the side that writes it; `apply` imports it to
# resolve it. One declaration, because a marker and its resolver spelled
# separately is how `$fromExport` came to be written by one half of the tool
# and answered by neither.
OPENAPI_MARKER = "$openApiFromExport"

# What an `mcp` source may say its transport is, by the word the inventory
# holds. Two vocabularies meet here and they are not the same one: the target
# takes `streamableHttp` or `sse` and nothing else, while the inventory's
# `transport` says how APIM reaches an upstream -- and for a tool projection
# that upstream is a REST backend, recorded as `http`, which is no MCP
# transport at all. `upstream.get("transport") or "streamableHttp"` copied
# either across, and `http` is truthy, so an inventory word landed in a target
# field. A table is what makes that impossible rather than fixed in one case:
# a word absent from it shapes no source and says so.
_TARGET_TRANSPORTS = {"streamableHttp": "streamableHttp", "sse": "sse"}


def _mcp_endpoints(server: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """The tool-server sources this APIM MCP server becomes, and what would not shape.

    Which kind depends on what the server's tools are. A passthrough or a
    federation router proxies MCP servers, so each upstream is an `mcp` source
    addressed at its own URL. A tool projection proxies nothing: its tools are
    operations of a REST API, and the target registers that API's OpenAPI
    contract as an `openApi` source instead. Reading `upstream` for both is
    what produced `{"kind": "mcp", "url": "https://orders.contoso.com/mcp"}` --
    the collector resolves a projection's upstream to the *source API's*
    backend, so the one address the gateway was given was a REST host with an
    MCP path stuck on the end, which nothing serves.

    The second return is every source that could not be shaped, in sentences.
    Each one is a thinner tool server than APIM serves today, so none of them
    may pass silently: they become the object's `incompleteReason`, which
    preflight blocks on before any write.
    """
    endpoints: list[dict[str, Any]] = []
    unshaped: list[str] = []
    if server.get("pattern") == "toolProjection":
        for source in server.get("openApiSources") or []:
            if source.get("exportable"):
                endpoints.append(_openapi_endpoint(source))
            else:
                unshaped.append(_unexportable_reason(source))
    else:
        for upstream in server.get("upstream") or []:
            if not upstream.get("url"):
                continue
            transport = _TARGET_TRANSPORTS.get(
                upstream.get("transport") or "streamableHttp"
            )
            if not transport:
                unshaped.append(
                    f"the upstream at {upstream['url']} is reached over "
                    f"{upstream.get('transport')!r}, and a tool-server source takes "
                    f"{_and_list(sorted(_TARGET_TRANSPORTS))} -- no source is registered for it, "
                    "because one carrying a transport the target does not define would be this "
                    "tool's invention rather than the source's configuration"
                )
                continue
            endpoints.append({
                "kind": "mcp",
                "required": True,
                # The target wants the absolute URL of the MCP endpoint, which is
                # the backend URL plus the path APIM proxies to -- the same join
                # mcp.upstream_url() makes for tool discovery. Registering the
                # bare backend host points the gateway at the site root.
                "mcp": {
                    "url": upstream["url"].rstrip("/") + (upstream.get("mcpPath") or "/mcp"),
                    "transport": transport,
                },
            })
    _namespace_endpoints(server, endpoints)
    return endpoints, unshaped


def _openapi_endpoint(source: dict[str, Any]) -> dict[str, Any]:
    """One REST contract, as the tool server's `openApi` source.

    The document itself cannot be in the plan, and the link to it must not be:
    APIM exports an API only to a storage blob behind a SAS URI valid for five
    minutes, so a `specSource` of `{"type": "url"}` would persist a credential
    in the plan file and point the gateway at an address that has expired by
    the time it reads it. The remaining shape is the inline one, and the
    document for it exists only at apply time -- hence a marker, carrying the
    ARM read that produces it, resolved against the service in the moment the
    payload is written.

    `$fromExport` was that marker once and nothing resolved it, so the literal
    went to Azure; the lesson taken is not "no markers" but "no marker without
    a resolver", which is why `apply` refuses every `$`-prefixed key it cannot
    answer for.
    """
    recipe = source.get("exportRecipe") or {}
    return {
        "kind": "openApi",
        "required": True,
        "openApi": {"specSource": {OPENAPI_MARKER: {
            "apiName": source.get("apiName"),
            "apiId": source.get("apiId"),
            # The ARM read, copied from what `collect` recorded, so a ready item
            # executes without re-deriving an ARM URL -- and so that what the
            # export is being asked for is reviewable in the plan.
            "url": (recipe.get("request") or {}).get("url"),
            "valuePath": recipe.get("valuePath"),
        }}},
    }


def _unexportable_reason(source: dict[str, Any]) -> str:
    """Why one REST contract cannot be had, in the two ways it happens."""
    name = source.get("apiName")
    if not source.get("apiType"):
        return (
            f"`{name}` is not in this inventory, so its OpenAPI contract cannot be exported: "
            "a tool projects from it, and the collection never returned the API itself. Collect "
            "it -- it may sit in a workspace or behind a read that failed -- and plan again"
        )
    return (
        f"`{name}` is a {source['apiType']}-typed API, and APIM exports an OpenAPI document only "
        "for an http-typed one, so there is no contract to register as a tool-server source. "
        "This is a limit of the source, not of the gateway or of this tool"
    )


def _mcp_object(asset_id: str, endpoints: list[dict[str, Any]],
                unshaped: list[str]) -> dict[str, Any]:
    """The `mcp create` inputs, saying plainly when they are not all of them.

    A tool server that reaches fewer sources than APIM does is a quiet loss --
    it answers `tools/list` and serves less -- so an object missing one is
    marked rather than shipped. Preflight blocks on the mark, which is the
    point: the operator decides before the write, not after a server is live
    with half its tools.
    """
    obj: dict[str, Any] = {"name": _slug(asset_id), "endpoints": endpoints}
    if unshaped:
        obj["configurationComplete"] = False
        obj["incompleteReason"] = "; ".join(unshaped)
    return obj


def _contract_evidence(server: dict[str, Any]) -> list[dict[str, Any]]:
    """The REST contracts behind a projection, as the reviewer needs to see them.

    APIM's own discriminator and this tool's reading of it, side by side: a
    contract that cannot be had is a decision the operator may want to check,
    and `exportable: false` alone does not say whether the remedy is to collect
    the API or to accept that APIM has no OpenAPI to give for it.
    """
    return [
        {
            "apiName": source.get("apiName"),
            "apiId": source.get("apiId"),
            "apiType": source.get("apiType"),
            "exportable": bool(source.get("exportable")),
        }
        for source in server.get("openApiSources") or []
    ]


def _unshaped_note(unshaped: list[str]) -> str:
    """What will be missing from the tool server, said while the choice is open."""
    if not unshaped:
        return ""
    return f"{len(unshaped)} source(s) could not be shaped: " + "; ".join(unshaped) + "."


def _widening_note(server: dict[str, Any], apis: dict[str, dict[str, Any]]) -> str:
    """How much more than APIM's tools the exported contract carries.

    APIM projects the operations an operator chose, one tool each; the export
    is of the whole API. So a tool server built from the contract can offer
    tools APIM is not offering today, which is a widening and not a loss, and
    the kind that goes unnoticed because everything that worked still works.
    The target narrows it back with `allowList`, and this plan composes none:
    how the gateway names a tool it derives from an OpenAPI operation is not
    established here, and an allow list written against the wrong names would
    block every tool instead of the surplus.
    """
    projected = len(server.get("tools") or [])
    operations = 0
    for source in server.get("openApiSources") or []:
        row = apis.get(str(source.get("apiId")))
        if not row:
            # Nothing is claimed about an API that is not in the inventory;
            # `_unexportable_reason` already says that one cannot be exported.
            continue
        operations += len(row.get("operations") or [])
    if not projected or operations <= projected:
        return ""
    return (
        f"APIM projects {projected} tool(s) from {operations} operation(s), and the exported "
        f"contract carries all {operations}, so the tool server can expose "
        f"{operations - projected} the source does not. The target narrows that with an "
        "`allowList`, which this plan does not compose: set one on the server after the run, or "
        "accept the wider surface."
    )


def _and_list(values: list[str]) -> str:
    """`a`, `a` and `b`, `a`, `b` and `c` -- a list a sentence can contain."""
    quoted = [f"`{value}`" for value in values]
    if len(quoted) <= 1:
        return "".join(quoted)
    return ", ".join(quoted[:-1]) + f" and {quoted[-1]}"


def _namespace_endpoints(server: dict[str, Any], endpoints: list[dict[str, Any]]) -> None:
    """Give every source the `namespace` the target requires.

    `mcp create` rejects an endpoint without one, and APIM has no equivalent
    field to carry over: a passthrough API proxies one upstream and names
    nothing. The server's own name is the natural identifier for its only
    source; additional sources are suffixed so the set stays unique.
    """
    base = _slug(server["id"])
    for index, endpoint in enumerate(endpoints):
        endpoint["namespace"] = base if index == 0 else f"{base}-{index + 1}"


# Sections, control flow and the fragment root wrap policy statements; anything
# else that wraps an element makes that element its configuration, not a policy
# of its own. `retry` and `wait` are here because they hold real policies: their
# children were read as configuration and never reached rule selection at all,
# and once every element is counted that silence would have been counted as a
# statement being configured.
_STATEMENT_WRAPPERS = {
    "inbound", "backend", "outbound", "on-error", "fragment", "retry", "wait",
    *policy_mod.CONDITIONAL_WRAPPERS,
}


def _is_policy_statement(element: dict[str, Any]) -> bool:
    """True for a policy statement, false for a policy's configuration children.

    ``<set-header><value>…</value></set-header>`` is one decision, not two: the
    ``<value>`` child is how the header is configured. Walking it separately
    produced phantom items named after configuration elements.
    """
    return all(name in _STATEMENT_WRAPPERS for name in policy_mod.ancestors(element))


# Dispositions ranked by how much they claim. An element reached by two routes
# can be excluded on one and raise an item on the other -- a fragment included
# plainly by one API and inside a `choose` by another -- and the stronger claim
# is the one the tally should carry.
_DISPOSITION_RANK = {
    "notApplicable": 0, "handled": 1, "classified": 2, "unrecognised": 3, "unresolved": 4,
}


def _note(dispositions: dict[int, str], key: int, disposition: str) -> None:
    current = dispositions.get(key)
    if current is None or _DISPOSITION_RANK[disposition] > _DISPOSITION_RANK[current]:
        dispositions[key] = disposition


def _unique_arrivals(arrivals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per asset, scope and route, so a fragment reads once per way in."""
    seen: set[tuple[Any, ...]] = set()
    out: list[dict[str, Any]] = []
    for arrival in arrivals:
        key = (arrival["assetId"], arrival["policyId"], arrival["section"],
               arrival["underConditional"], tuple(arrival["via"]))
        if key not in seen:
            seen.add(key)
            out.append(arrival)
    return out


def _level_of(document: dict[str, Any]) -> str | None:
    return (document.get("scope") or {}).get("level")


def _name_of(document: dict[str, Any]) -> str | None:
    return (document.get("scope") or {}).get("name")


def _is_expression(value: Any) -> bool:
    """Whether an attribute holds APIM's `@(...)` rather than a literal."""
    return isinstance(value, str) and value.lstrip().startswith("@")


# Every condition `partialWhen` can name, each beside the test it runs. The
# mapping *is* the declaration: a condition exists exactly when it has an entry
# here, so there is no list to keep in step with the code -- the same reason
# `dispatch.Selector` both performs a match and states what the match looks at.
#
# It has to be stated at all because this vocabulary had two declarations and no
# join between them: `$defs.partialWhen` in rules.schema.json said what was
# *legal*, this function said what *did* anything, and nothing compared the two.
# Closing the schema to a named set only answered one direction. The other --
# adding a condition to the schema and to a rule and forgetting the predicate --
# compiled clean and left the rule inert, so an element kept the stronger
# verdict while the rule existed to say the mapping was lossy. That is a failed
# inference reading as a confident negative, which is the one way this tool must
# not fail. `compile.check_partial_when_conditions` reads this and holds both
# rules.json and the schema to it.
_PARTIAL_WHEN: dict[str, Callable[[Any, dict[str, Any], bool], bool]] = {
    # The only condition whose value carries information: it names the attribute
    # whose value has to be an expression, rather than asking about the element
    # as a whole.
    "attributeIsExpression": lambda attribute, element, _conditional: _is_expression(
        (element.get("attributes") or {}).get(attribute or "")
    ),
    "hasExpression": lambda _value, element, _conditional: bool(element.get("expressionIds")),
    # The caller's branch counts as much as the element's own: a fragment pulled
    # in under a `choose` runs conditionally however unconditionally its own body
    # reads.
    "underConditional": lambda _value, element, conditional: bool(
        conditional or policy_mod.under_conditional(element)
    ),
}

PARTIAL_WHEN_CONDITIONS: tuple[str, ...] = tuple(_PARTIAL_WHEN)
"""The conditions the planner implements, derived from the predicates rather
than written down beside them, for `compile` to check the rules and the schema
against."""


def _apply_partial_when(
    rule: dict[str, Any], element: dict[str, Any], *, under_conditional: bool = False
) -> dict[str, Any]:
    """Demote a mapping to partial when one of the rule's conditions holds.

    A token limit maps natively; it becomes a decision only because its caller
    partition is an expression APIM evaluates and the target cannot. A backend
    selection is carried by the alias pool; it becomes a decision when the
    source picked the backend with an expression or inside a ``choose``,
    because the pool holds the backends and not the rule that chose among them.

    Any one condition demotes. Requiring all of them would let an element that
    trips a single one read as cleanly mapped, which is the reading this exists
    to prevent. Only the conditions the rule names are asked, so a rule says
    nothing by leaving one out.
    """
    condition = rule.get("partialWhen")
    if not condition:
        return rule
    unknown = sorted(set(condition) - set(_PARTIAL_WHEN))
    if unknown:
        # Loud rather than ignored. Skipping an unknown condition is precisely
        # the inert rule this registry exists to make impossible, and silence
        # would put it back one layer down. `compile` catches it offline for the
        # bundled rules; `plan --rules` can still be pointed at a file that
        # never compiled, and this is what that file gets.
        raise CapabilityError(
            f"a rule demotes on partialWhen {unknown}, which the planner does not implement, "
            f"so the condition never holds and the element keeps the stronger verdict. "
            f"It implements {list(_PARTIAL_WHEN)}. Run `migrate-apim compile` on these rules."
        )
    if not any(_PARTIAL_WHEN[name](value, element, under_conditional)
               for name, value in condition.items()):
        return rule
    return {**rule, "verdict": "partial", **(rule.get("partial") or {})}


# APIM attribute -> target policy field, for the mappings that are direct.
_POLICY_FIELDS: dict[str, dict[str, str]] = {
    "tokenLimit": {"tokens-per-minute": "count", "counter-key": "counterKey"},
    "requestRateLimit": {"calls": "callsPerPeriod", "renewal-period": "periodSeconds",
                         "counter-key": "counterKey"},
    "ipFilter": {"action": "action"},
}

# Target policies whose configuration lives in child elements, so attributes
# alone cannot complete the object.
_POLICY_NEEDS_CHILDREN = {"ipFilter"}


def _cidr_cover(start: Any, end: Any) -> list[str]:
    """The exact set of CIDR blocks covering an inclusive address range.

    Empty when either end is not an address, or they are of different families,
    so the caller reports what it could not convert rather than writing a filter
    that lets through what the source blocked.
    """
    try:
        first, last = ipaddress.ip_address(str(start).strip()), ipaddress.ip_address(str(end).strip())
        return [str(network) for network in ipaddress.summarize_address_range(first, last)]
    except (ValueError, TypeError):
        return []


def is_master_subscription(entry: dict[str, Any]) -> bool:
    """Identify APIM's built-in subscription, not a user-selected display name."""
    identifier = (entry.get("id") or "").rstrip("/").casefold()
    return (
        (entry.get("name") or "").casefold() == "master"
        or identifier == "subscription:master"
        or identifier.endswith("/subscriptions/master")
    )


def _key_objects(subscriptions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One gateway key per ordinary APIM subscription that was carrying callers.

    The key *value* never crosses: APIM will not hand it over and the gateway
    will not take one. So these are new keys with the old names, and every
    caller is re-keyed from `api-key list-secrets`, which only the operator runs.
    """
    objects = []
    for entry in subscriptions:
        if is_master_subscription(entry):
            continue
        name = _slug(entry.get("name") or "")
        if not name:
            continue
        objects.append({
            "name": name,
            "displayName": entry.get("displayName") or entry.get("name"),
            "replaces": {
                "subscriptionId": entry.get("id"),
                "scope": entry.get("scope"),
                # Said on the object so it reaches the report: a key that is
                # created is not a caller that still works.
                "valueCarriedOver": False,
            },
        })
    return objects


def _objects_or_none(capability_id: str | None, objects: list[dict[str, Any]]) -> dict[str, Any]:
    """A target, or nothing at all when there is no object to apply."""
    return {"capability": capability_id, "objects": objects} if objects else {}


# How strict one policy is against another of the same type, lowest first. Only
# used to choose which of several source policies becomes the one gateway-wide
# baseline, where the conservative choice is the one no source exceeded.
def _strictness(target_type: str, settings: dict[str, Any]) -> tuple[float, float]:
    def number(value: Any, default: float) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    if target_type == "tokenLimit":
        return (number(settings.get("count"), float("inf")), 0.0)
    if target_type == "requestRateLimit":
        calls = number(settings.get("callsPerPeriod"), float("inf"))
        period = number(settings.get("periodSeconds"), 1.0) or 1.0
        # Calls per second, so 60/minute and 1/second rank as the same limit.
        return (calls / period, calls)
    return (0.0, 0.0)


def _policy_settings(target_type: str, member: dict[str, Any]) -> dict[str, Any]:
    mapping = _POLICY_FIELDS.get(target_type, {})
    attributes = member.get("attributes") or {}
    return {
        field: attributes.get(attribute)
        for attribute, field in mapping.items()
        if attributes.get(attribute) is not None
    }


def _unmapped_attributes(target_type: str, member: dict[str, Any]) -> dict[str, Any]:
    """Source attributes the target has no field for.

    `llm-token-limit` on the bugbash instance carried a 5000/Hourly quota and
    `estimate-prompt-tokens` beside the per-minute rate. Only the rate maps, so
    the other two did not travel -- and the step that applied the rate reported
    `verified`, which read as the whole policy having moved.
    """
    mapping = _POLICY_FIELDS.get(target_type, {})
    return {
        name: value for name, value in (member.get("attributes") or {}).items()
        if name not in mapping and value is not None
    }


def _policy_signature(element: dict[str, Any], rule: dict[str, Any], has_expression: bool) -> str:
    """Elements deciding the same thing the same way batch into one item.

    Only attributes the rule says are decision-relevant take part: two token
    limits with different ceilings but the same counter key are one decision
    about partitioning, not two.

    The item id is derived from this, so anything in here is something a
    settled decision is keyed on, and moving it sends every prior answer to
    `orphanedDecisions`. How the item is *answered* is not in here, and was:
    across all 62 elements the collector classifies, times expression true and
    false, times every `partialWhen` either way, no element's answer varies
    while the rest of the signature holds, so it separated nothing. Taking it
    out moved these ids once -- the labels it hashed are gone either way -- and
    is what stops the next change to the rules vocabulary moving them again.
    """
    batch_on = rule.get("batchOn")
    attributes = element.get("attributes") or {}
    relevant = {key: attributes.get(key) for key in batch_on} if batch_on else {}
    return digest({
        "element": element["name"], "verdict": rule["verdict"],
        "expression": has_expression, "attributes": relevant,
    })[7:19]


def _shape_digest(item: dict[str, Any]) -> str:
    """What makes an answer valid: the question and the choices, not the wording."""
    return digest({
        "kind": item["kind"], "verdict": item["verdict"],
        "capabilityId": item["capabilityId"],
        "options": sorted(option["value"] for option in item["options"]),
    })


def _member_key(member: dict[str, Any]) -> str:
    """A stable, readable name for one member of a batched item.

    Batches identify their members differently -- a policy by what it governs
    and where it is written, a model by name -- so the key comes from whichever
    identity the member actually carries. Assuming the policy shape named every
    model member `None#None`: they collapsed onto one key, each digest overwrote
    the last, and a change to any member but the final one went unnoticed.

    A policy member leads with the asset because one element now reaches
    several: a fragment included by four APIs is written once and governs four
    times, and keying on where it is written alone would collapse the four onto
    one digest -- so adding a fifth API would leave a settled decision reading
    as unchanged.
    """
    if member.get("assetId") and member.get("policyId"):
        # The route as well as the destination. One API can include one
        # fragment twice, and those two members agree on everything else.
        route = "+".join(member.get("arrival") or []) or "direct"
        return "#".join([
            str(member["assetId"]), str(member["policyId"]), str(member.get("path") or ""),
            str(member.get("section") or ""), route,
        ])
    for keys in (("policyId", "path"), ("modelName",), ("name",), ("id",)):
        values = [member.get(key) for key in keys]
        if all(value is not None for value in values):
            return "#".join(str(value) for value in values)
    return digest(member)


def _member_digests(item: dict[str, Any]) -> dict[str, str]:
    """Per-member source facts, so one changed member does not unsettle the rest."""
    members = (item.get("evidence") or {}).get("members")
    if isinstance(members, list) and members:
        result = {_member_key(member): digest(member) for member in members}
        routing = item["evidence"].get("celRouting")
        if routing:
            result["routing source and alias backends"] = digest(routing)
        return result
    return {item["source"].get("assetId") or item["id"]: digest(item.get("evidence") or {})}


def _summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    unsettled = [item for item in items if item["status"] in {NEEDS_DECISION, STALE}]
    return {
        "total": len(items),
        "byStatus": counts,
        "unsettled": len(unsettled),
        "blocking": sum(1 for item in unsettled if item.get("blocking")),
        "byKind": _tally(unsettled, "kind"),
    }


def _tally(items: list[dict[str, Any]], field: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        key = item.get(field) or "none"
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def build_plan(
    inventory: dict[str, Any],
    capabilities: CapabilityMap,
    *,
    previous: dict[str, Any] | None = None,
    target: str | None = None,
) -> dict[str, Any]:
    return PlanBuilder(inventory, capabilities, previous=previous, target=target).build()
