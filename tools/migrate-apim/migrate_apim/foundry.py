"""Resolve Azure AI Foundry (Cognitive Services) backends to real deployments.

APIM and Foundry live in the same cloud, so for Azure model backends the tool
does not have to guess which models sit behind an endpoint: it resolves the
backend URL to an ARM account and lists that account's deployments. The result
carries exactly what an AI Gateway ``model`` registration needs -- the
deployment's ARM id, model name, and model version.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from .arm import ArmAuthError, ArmClient, ArmError, newest_api_version
from .ids import normalize_arm_id

DEFAULT_API_VERSION = "2025-06-01"


@dataclass
class FoundryAccount:
    resource_id: str
    name: str
    resource_group: str
    subscription_id: str
    location: str
    kind: str
    sku: str | None
    hosts: set[str] = field(default_factory=set)
    custom_subdomain: str | None = None
    public_network_access: str | None = None
    disable_local_auth: bool | None = None
    deployments: list[dict[str, Any]] | None = None
    deployments_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "resourceId": self.resource_id,
            "name": self.name,
            "resourceGroup": self.resource_group,
            "subscriptionId": self.subscription_id,
            "location": self.location,
            "kind": self.kind,
            "sku": self.sku,
            "customSubDomainName": self.custom_subdomain,
            "publicNetworkAccess": self.public_network_access,
            "disableLocalAuth": self.disable_local_auth,
            "hosts": sorted(self.hosts),
            "deployments": self.deployments,
            "deploymentsError": self.deployments_error,
        }


class FoundryResolver:
    """Index of Cognitive Services accounts, keyed by endpoint hostname."""

    def __init__(self, client: ArmClient, *, api_version: str | None = None) -> None:
        self.client = client
        self.api_version = api_version or newest_api_version(
            "Microsoft.CognitiveServices", "accounts"
        ) or DEFAULT_API_VERSION
        self._by_host: dict[str, FoundryAccount] = {}
        self._by_id: dict[str, FoundryAccount] = {}
        self._scanned: set[str] = set()
        self.errors: list[dict[str, str]] = []

    # -- indexing -----------------------------------------------------------

    def scan_subscription(self, subscription_id: str) -> int:
        if subscription_id in self._scanned:
            return 0
        self._scanned.add(subscription_id)
        url = f"/subscriptions/{subscription_id}/providers/Microsoft.CognitiveServices/accounts"
        try:
            accounts = self.client.list(url, self.api_version)
        except ArmAuthError:
            raise
        except ArmError as exc:
            self.errors.append({"subscriptionId": subscription_id, "error": str(exc)})
            return 0
        for raw in accounts:
            self._index(raw)
        return len(accounts)

    def _index(self, raw: dict[str, Any]) -> FoundryAccount:
        resource_id = raw.get("id") or ""
        existing = self._by_id.get(resource_id.lower())
        if existing:
            return existing
        props = raw.get("properties") or {}
        hosts: set[str] = set()
        for url in [props.get("endpoint")] + list((props.get("endpoints") or {}).values()):
            host = (urlsplit(url or "").hostname or "").lower()
            if host:
                hosts.add(host)
        parts = resource_id.strip("/").split("/")
        account = FoundryAccount(
            resource_id=resource_id,
            name=raw.get("name") or "",
            resource_group=parts[3] if len(parts) > 3 else "",
            subscription_id=parts[1] if len(parts) > 1 else "",
            location=raw.get("location") or "",
            kind=raw.get("kind") or "",
            sku=(raw.get("sku") or {}).get("name"),
            hosts=hosts,
            custom_subdomain=props.get("customSubDomainName"),
            public_network_access=props.get("publicNetworkAccess"),
            disable_local_auth=props.get("disableLocalAuth"),
        )
        self._by_id[resource_id.lower()] = account
        for host in hosts:
            self._by_host.setdefault(host, account)
        return account

    # -- lookup -------------------------------------------------------------

    def by_url(self, url: str | None) -> FoundryAccount | None:
        host = (urlsplit(url or "").hostname or "").lower()
        if not host:
            return None
        return self._by_host.get(host)

    def by_resource_id(self, resource_id: str | None) -> FoundryAccount | None:
        resource_id = normalize_arm_id(resource_id)
        if not resource_id:
            return None
        account = self._by_id.get(resource_id.strip("/").lower()) or self._by_id.get(resource_id.lower())
        if account:
            return account
        # The account may live in a subscription we have not scanned; fetch it directly.
        raw = None
        try:
            raw = self.client.get_json(resource_id, self.api_version)
        except ArmAuthError:
            raise
        except ArmError as exc:
            self.errors.append({"resourceId": resource_id, "error": str(exc)})
            return None
        return self._index(raw) if raw else None

    def load_deployments(self, account: FoundryAccount) -> list[dict[str, Any]]:
        if account.deployments is not None:
            return account.deployments
        try:
            raw = self.client.list(f"{account.resource_id}/deployments", self.api_version)
        except ArmAuthError:
            raise
        except ArmError as exc:
            account.deployments = []
            account.deployments_error = str(exc)
            self.errors.append({"resourceId": account.resource_id, "error": str(exc)})
            return account.deployments
        account.deployments = [_deployment(entry) for entry in raw]
        return account.deployments

    def accounts(self) -> list[FoundryAccount]:
        return list(self._by_id.values())


def _deployment(raw: dict[str, Any]) -> dict[str, Any]:
    props = raw.get("properties") or {}
    model = props.get("model") or {}
    sku = raw.get("sku") or {}
    return {
        "name": raw.get("name"),
        "resourceId": raw.get("id"),
        "modelName": model.get("name"),
        "modelVersion": model.get("version"),
        "modelFormat": model.get("format"),
        "modelSource": model.get("source"),
        "sku": {"name": sku.get("name"), "capacity": sku.get("capacity")},
        "provisioningState": props.get("provisioningState"),
        "raiPolicyName": props.get("raiPolicyName"),
        "versionUpgradeOption": props.get("versionUpgradeOption"),
        "capabilities": props.get("capabilities"),
    }


# A deployment's capabilities map is declared by Foundry, so which routes a model
# can serve is read rather than guessed. Capabilities with no target -- assistants
# and agents among them -- simply have no entry.
_CAPABILITY_ROUTES = {
    "chatcompletion": "/openai/v1/chat/completions",
    "chatcompletions": "/openai/v1/chat/completions",
    "responses": "/openai/v1/responses",
    "embeddings": "/openai/v1/embeddings",
}


def _declares(value: Any) -> bool:
    """Whether a capability's value says the deployment has it.

    Foundry reports these as the strings `"true"` and `"false"`, so the value
    has to be compared rather than tested: `bool("false")` is True, which is
    the trap that made reading the key enough. A deployment carrying
    `chatCompletion: "false"` is stating it cannot serve that route.
    """
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() == "true"


def supported_endpoints(deployment: dict[str, Any]) -> list[str]:
    """The publishable routes this deployment declares it can serve.

    The value matters as much as the key. Reading only the key published
    `Microsoft-Decision-1` -- `chatCompletion: "false"` -- on
    `/openai/v1/chat/completions`, where it registered cleanly and could only
    ever fail at the upstream.
    """
    capabilities = deployment.get("capabilities") or {}
    found: list[str] = []
    for name, value in capabilities.items():
        route = _CAPABILITY_ROUTES.get(str(name).lower())
        if route and _declares(value) and route not in found:
            found.append(route)
    return sorted(found)


def provider_endpoint(account: FoundryAccount) -> str | None:
    """The base URL an AI Gateway model provider calls this account on.

    Read off the account, never off whatever APIM points at. `endpoint` on a
    Foundry provider is a *base* URL -- "Base URL of the Foundry provider
    endpoint", says the CLI -- and the gateway appends the published route to
    it. APIM's backend URL for an Azure OpenAI backend ends in `/openai`, so
    copying it across registers a provider that calls
    `https://<account>.cognitiveservices.azure.com/openai/openai/v1/chat/completions`
    and 404s. Nothing short of an inference call finds it: the provider is
    created, reads back `verified`, and looks migrated.

    `None` says the endpoint is unknown, which happens when the account's own
    hosts could not be read. It is not an invitation to fall back on APIM's
    URL -- that is the defect -- so each caller states what it does with it.
    """
    return f"https://{sorted(account.hosts)[0]}/" if account.hosts else None


def target_model_registration(account: FoundryAccount, deployment: dict[str, Any]) -> dict[str, Any]:
    """Shape a resolved deployment the way an AI Gateway model registration wants it."""
    return {
        "providerKind": "Foundry",
        "deployment": {
            "modelName": deployment.get("modelName"),
            "modelVersion": deployment.get("modelVersion"),
            "resourceId": deployment.get("resourceId"),
        },
        "supportedEndpoints": supported_endpoints(deployment),
        "providerEndpoint": provider_endpoint(account),
        "providerResourceIds": [account.resource_id],
    }




def resolved_model(account: FoundryAccount, deployment: dict[str, Any],
                   **extra: Any) -> dict[str, Any]:
    """One resolved-deployment record, with the reading the rules narrow on.

    Both callers built this shape literally and neither named the routes the
    model can serve anywhere a rule could reach, so a deployment serving only
    images or transcription was registered exactly like one serving chat.
    `inferenceRoutes` is that list, rendered here from the registration so the
    two cannot disagree about it.
    """
    registration = target_model_registration(account, deployment)
    record: dict[str, Any] = {
        "deploymentName": deployment["name"],
        "modelName": deployment["modelName"],
        "modelVersion": deployment["modelVersion"],
        "modelFormat": deployment["modelFormat"],
        "sku": deployment["sku"],
        "raiPolicyName": deployment["raiPolicyName"],
        # The same list the registration carries, not a second reading of it:
        # `--supported-endpoints` is what `model create` requires, so the rules
        # narrow on the routes themselves rather than on a verdict about them.
        # A rule cannot reach into `target`, which is this tool's shaping of
        # the record, so it is named here where the subject is the model.
        "inferenceRoutes": registration["supportedEndpoints"],
        "target": registration,
    }
    record.update(extra)
    return record
