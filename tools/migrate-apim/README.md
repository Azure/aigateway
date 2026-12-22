# migrate-apim

Inventory the AI assets of an Azure API Management instance, shaped for migration to
[Azure AI Gateway](https://ai.gateway.azure.com) (`Microsoft.ApiManagement/aigateways`).

1. **What AI workload is actually running in this APIM?** Models, MCP servers, and A2A agents —
   and nothing else.
2. **What would it take to reproduce it on AI Gateway?** Every asset is captured decomposed into
   the target's building blocks, so the gap is a comparison rather than an interpretation.

---

## The workflow this is built for

An agent cannot do a migration like this in one pass. It collects, proposes, asks the operator
about the parts that do not translate, records what they decide, and only then emits something
executable:

```
          ┌─────────────┐
  APIM ──▶│   collect   │──▶ inventory.json    facts only, no verdicts, no secrets
          └─────────────┘
                 │
          ┌─────────────┐
          │    plan     │──▶ plan.json         proposed, then adapted in place
          └─────────────┘         ▲
                 │                │  agent + operator settle what does not map
                 │                └────────────── re-run; adaptations survive
          ┌─────────────┐
          │    apply    │──▶ one object at a time, journalled and resumable
          └─────────────┘
```

**`plan.json` is the one living artifact.** Every item arrives proposed, with a rationale and its
options spelled out; `needs-decision` means "confirm or change this", not "the tool has no opinion".
Adapting an item means setting `status` and `decision` on it — nothing else.

Re-running `plan` is safe and is the normal way to work. Adapted items are preserved, and an item is
re-opened only when the APIM facts **it** rested on changed, with `staleReason` saying what moved.
An unrelated change never disturbs settled work.

| Artifact | Produced by | Adapted | Contains |
| --- | --- | --- | --- |
| `inventory.json` | `collect` | no | What APIM holds, verbatim, plus resolved Azure deployments |
| `plan.json` | `plan` | **yes, in place** | One item per source aspect: proposal, options, evidence, and pre-shaped target objects |
| `journal.json` | `apply` | no | Attempts and resume state |

---

## Running it

Python 3.10+ and the Azure CLI, signed in (`az login`). No other dependencies, so there is
nothing to install — the package runs from wherever it already is:

```bash
PYTHONPATH=<tool-dir> python3 -m migrate_apim.cli --help
```

`<tool-dir>` is this directory. The [coding-agent plugin](../../README.md#coding-agent-plugin)
ships it, so installing the plugin already put a copy on disk — under
`${CLAUDE_PLUGIN_ROOT}/tools/migrate-apim` in Claude Code. A clone of the repository works the
same way.

Installing the `migrate-apim` command is a convenience for working from a clone:

```bash
cd tools/migrate-apim
pip install -e .                       # installs the 'migrate-apim' command
pip install -e '.[dev]'                # adds jsonschema (strict validate) and pytest
```

Do not point `pip install -e` at the plugin's copy. That path is pinned to one commit, so the
editable install breaks the next time the plugin updates.

Every example below writes `migrate-apim`. Without the installed command, that is
`PYTHONPATH=<tool-dir> python3 -m migrate_apim.cli`.

Credentials come from the Azure CLI, which the tool resolves on `PATH` the way the shell does —
including `az.cmd` on Windows. If `az` is missing or not logged in, every command says so on the
first line and exits; it never reports that as an empty or missing resource.

Progress goes to **stderr** and results to stdout, so `-o -` can be piped. A PowerShell host may
surface that progress as a `NativeCommandError`: it is a heartbeat, not a failure. Judge a run by
its exit code, or pass `--quiet`.

## Usage

```bash
# Inventory everything AI-related in one APIM instance
migrate-apim collect --apim apim-gateway-demo -g a365-gateway-governance -o inventory.json

# Propose a migration plan, then re-run it after adapting items in place
migrate-apim plan --inventory inventory.json -o plan.json
migrate-apim plan --inventory inventory.json -o plan.json --probe-cli   # check the installed az extension too

# Fill in a provider's model list where it needs the backend credential
migrate-apim resolve-models --inventory inventory.json --allow-secret-use all

# Narrow the scope
migrate-apim collect --apim <name> -g <rg> --family mcp --family a2a
migrate-apim collect --apim <name> -g <rg> --include-api 'aoai-*' --exclude-api 'legacy-*'

# Foundry accounts in other subscriptions
migrate-apim collect --apim <name> -g <rg> --foundry-subscription <sub-id>

# Check and read. `summary` dispatches on the artifact's `kind` and refuses one it does not read
migrate-apim validate inventory.json
migrate-apim summary inventory.json --format markdown
migrate-apim summary plan.json                              # what is open, ready, prerequisite
migrate-apim summary plan.json --unsettled                  # every open item in full
migrate-apim summary plan.json --item set-header            # one item, by id or by the label printed above

# Check the contract itself: that the catalog names commands the pinned CLI has,
# and that every rule is one the planner can actually select and does read
migrate-apim compile
migrate-apim compile --strict                       # warnings count as failures too
migrate-apim compile --newest-release "$(git tag --list 'cli-v*')"  # anything newer out?
```

**Artifacts are read BOM-tolerantly and written without one.** The plan is meant to be edited, and
PowerShell's `Set-Content -Encoding utf8` writes a byte-order mark that `json.loads` rejects — so a
round trip through the shell this tool is most often driven from used to come back as a corrupt
plan.

**Exit codes.** `0` is a clean run, including a rehearsal that wrote nothing; `1` is a blocking
preflight finding, a failed step, or an unreadable artifact; `2` is a bad invocation. Everything
readable goes to stderr either way.

`collect` is read-only. It issues `GET` requests only, and never calls a `list*` secret action.
Running it needs `Reader` on the APIM instance, plus `Reader` on any Cognitive Services account
you want resolved. It prints a heartbeat per collection to stderr, because a run is dozens of
serial round trips and a slow network is otherwise indistinguishable from a hang.

**Operation policies are opt-in.** APIM exposes no bulk read for them, so collecting them costs one
round trip per operation — on one real instance that was 110 of 171 reads, nearly all returning 404,
and it took the run from 37 seconds to over eight minutes. Skipping them is recorded twice, because
"not collected" must never read as "none exist": a `notCollected` entry in `collection.coverage`
with the number skipped, and `policyRefs.operationPoliciesCollected: false` on each asset.

`plan` carries it a third time, as a non-blocking decision naming this flag. The inventory was
honest about the skip from the start and the plan was silent, so an agent checking coverage for
failed reads — which is what it was told to check — reported coverage clean over 132 unread policy
documents. It can be accepted, unlike a failed read: the skip is one flag away from being undone,
so "I know, and I am migrating without them" is an answer, made once and on purpose.

<details>
<summary>All <code>collect</code> options</summary>

| Option | Purpose |
| --- | --- |
| `--apim`, `-g`, `--subscription` | Target, by name plus resource group or by full ARM id |
| `--api-version` | APIM control-plane version (default `2025-09-01-preview`; MCP and A2A fields need this or newer) |
| `--cognitive-api-version` | Cognitive Services version (default: newest stable, discovered at run time) |
| `--workspace` | Repeatable. `all` (default) walks every workspace; `none` restricts the scan to the service scope |
| `--family` | Repeatable: `models`, `mcp`, `a2a` (default: all three) |
| `--include-api` / `--exclude-api` | Glob overrides for the model-API heuristic |
| `--foundry-subscription` | Extra subscription to scan for Cognitive Services accounts |
| `--no-foundry` | Skip ARM deployment resolution |
| `--no-policy-xml` | Keep the normalized element list, drop the raw XML |
| `--operation-policies` | Also read a policy for every operation. Off by default: APIM has no bulk read, so it costs one round trip each |
| `--fast` | Skip operation enumeration for non-MCP APIs (faster, weaker model detection) |
| `--max-apis` | Stop after N APIs, for a smoke run |

</details>

---

## What gets inventoried

### Asset families

APIM models two of the three families as first-class API types, and the third not at all.

| Family | How APIM represents it | How the tool finds it |
| --- | --- | --- |
| **MCP servers** | `type: "mcp"`, with `mcpProperties`, `backendId`, and `mcpTools`/`apis/{id}/tools` | Deterministic, from the API type |
| **A2A agents** | `type: "a2a"`, with `isAgent`, `a2aProperties`, `agent`, `jsonRpcProperties` | Deterministic, from the API type |
| **Model APIs**, unified | `type: "unifiedModelApi"` over `type: "languageModel"` backends | Deterministic, from the API type |
| **Model APIs**, proxied | Nothing. An Azure OpenAI or Bedrock endpoint is an ordinary `http` API | **Weighted evidence**, see below |

Model APIs come in two forms, and only one of them needs guessing. APIM's **unified model API** is
first-class: one OpenAI-compatible surface fanning out to `languageModel` backends, each declaring
its `apiFormat` and `model` outright. That declaration is authoritative and beats every heuristic —
including the provider host, which can disagree with it. A backend on a `*.services.ai.azure.com`
host speaking `anthropic-messages` is a **Custom** provider on the target, not a Foundry one, which
is exactly how a live AI Gateway models the same upstream.

The older form — an Azure OpenAI or third-party endpoint published as a plain `http` API — has no
marker at all, and is where the scoring below applies.

A fourth family, **model providers**, is derived rather than read: it is the set of upstream model
endpoints referenced by a backend or a service URL. It exists as its own asset because AI Gateway's
first building block is a provider, and because APIM routinely holds a model backend that *no API
publishes* — reached only from a `send-request` policy, or left orphaned. The live instance this was
built against had exactly that: a Foundry backend with an API key and no API in front of it.

### Model-API detection

There is no field to read, so detection is scored, and both the score and the evidence are written
into the output for the agent to show the operator.

| Signal | Weight | Why |
| --- | --- | --- |
| Backend `resourceId` points at `Microsoft.CognitiveServices/accounts` | 60 | Unambiguous |
| Backend or service URL host matches a known provider | 50 | `*.openai.azure.com`, `api.anthropic.com`, `bedrock-runtime.*.amazonaws.com`, and ~15 more |
| An LLM-specific APIM policy is in effect | 40 | `azure-openai-token-limit`, `llm-semantic-cache-lookup`, … |
| Backend name follows APIM's AI import convention | 30 | `*-openai-endpoint`, `*-ai-endpoint` — what the "Import AI API" wizard creates |
| Operations expose inference routes | 25 | `/chat/completions`, `/v1/messages`, `/embeddings`, `:generateContent`, … |
| Backend credential uses the AI import named-value convention | 15 | `*-LLM` |
| Name, path, or title suggests a model API | 10 | Weakest signal; never sufficient alone |

The two naming-convention signals exist because of a real case: an API fronting an unrecognized
provider host (`https://api.meta.ai`) through wildcard `/*` operations, with no LLM policy. Host,
path, and policy all see nothing; only the `-openai-endpoint` backend and the `-LLM` named value
give it away. Together they reach `medium` — enough to raise it, not enough to assume it — and the
provider is reported as `unknown` rather than guessed.

`high` ≥ 50, `medium` ≥ 25, `low` ≥ 10, below that the API is excluded. **Every excluded API is
listed** in `excludedApis` with its reason and whatever signals it did produce, so the agent can
prove nothing was dropped silently — and so a `low`-confidence call is a question for the operator,
not a silent decision. `--include-api` forces an API in with `confidence: "forced"`.

### Model resolution, per provider

The point of resolving models is that AI Gateway registers *models*, not endpoints, and a Foundry
model registration needs the deployment's ARM id, model name, and model version.

| Provider | Resolution | Needs a credential |
| --- | --- | --- |
| **Any `languageModel` backend** | None needed: `languageModel.model` and `.apiFormat` are declared on the backend | No |
| **Microsoft Foundry / Azure OpenAI** | ARM: match the backend host or `resourceId` to a `Microsoft.CognitiveServices/accounts`, then list its `deployments` | No — same cloud, same token |
| OpenAI, Anthropic, Mistral, Groq, Together, DeepSeek, xAI, Perplexity, Google AI | `GET {endpoint}/v1/models` | Yes — `resolve-models` only |
| AWS Bedrock | `aws bedrock list-foundation-models` | Out of band |
| Google Vertex AI | `gcloud ai models list` | Out of band |
| Unrecognized host | Ask the operator | — |

Backend declarations and Foundry resolution both run inside `collect` because neither needs a
secret. Everything that does is deferred to `resolve-models`, which resolves the referenced secret
**in memory only**, calls the catalogue endpoint, and writes back model identifiers — never the
key. That keeps the default path provably secret-free.

`apiFormat` values are mapped to target endpoints from a table of formats verified on a live
service. An unrecognized value is normalized by substring and marked `formatResolution:
"inferred"`, or left `"unknown"` with null endpoints — never silently guessed into a wrong
endpoint.

Reading the account answers one more question, and it is not the one it looks like. **A Foundry
provider's `endpoint` is the account's own base URL, never APIM's backend URL.** `endpoint` is a
base the gateway appends the route to, and an Azure OpenAI backend in APIM ends in `/openai` — so
copying it across composes `…/openai/openai/v1/chat/completions` and 404s every inference call,
while the provider still reads back as verified, because the control plane stores whatever it is
given and nothing surfaces until a caller tries. The right value was already being derived in the
same run, for each resolved deployment, so `collect` records it once on the provider beside the
other account-derived facts and `plan` only reads it: neither side recomputes it and they cannot
drift apart. It goes on the provider rather than on its first model, because an account with no
deployments still registers a provider. An account nobody read has no base URL to offer, and
falling back to APIM's would reinstate the defect silently, so the endpoint is omitted and the item
carries a `plannerGap` — a blocking preflight finding that stops the run while the plan can still
be fixed. A `Custom` provider keeps the source URL verbatim: there is no account behind a custom
upstream to ask where it lives, and APIM's backend URL is both the only statement of it the source
has and the URL APIM itself calls.

### Read values versus inferred ones

Paths, names, and URL templates in APIM are operator-configured, so the inventory is careful about
which side of that line a value sits on. Nothing about a path is hard-coded: `source.path` and
`endpoints.basePath` are `properties.path` verbatim, and operation templates are recorded as
returned.

What *is* inferred is the dialect a caller speaks, because APIM does not declare it — it is read
from operation URL templates like `/chat/completions`. An operator can route a model API through a
wildcard `/*` or a custom template, and then no dialect is readable at all. So:

| Value | Basis | Marked as |
| --- | --- | --- |
| `endpoints.basePath`, `operations[].urlTemplate` | Read from APIM | — |
| `backendDialects` | Declared by the backend's `languageModel.apiFormat` | `backendDialectsDeclared: true` |
| `inboundDialects` | Inferred from operation templates | `inboundDialectsInferredFrom: "operationTemplates"` |
| `translation.status` | Comparison of the two | `translating`, `native`, or `indeterminate` |

`indeterminate` is the important one. An earlier version of this tool emitted a translation block
only when it could read both sides, which meant a wildcard route made a real gap *disappear* rather
than surface — the worst kind of wrong answer, because silence reads as "no problem". The block is
now always present when a backend dialect exists, and says plainly when the caller side could not
be determined and needs confirming with the operator.

#### The rule this generalizes to

**A failed inference must not render as an empty list, a null, or a safe-looking default.** Those
are the same shape as a confident negative answer, and a migration agent cannot tell them apart.
Auditing the collector for that one pattern turned up six more instances of it, all now fixed and
regression-tested:

| Where | What it used to say | What was wrong |
| --- | --- | --- |
| Backend auth | `mode: "none"` | Only the API's own policy was searched. An `authentication-managed-identity` inside an included fragment, or in the product or global policy, was missed — reporting a credentialed backend as called unauthenticated. Now resolves fragments and shared scopes, records `basis.policyScopesExamined`, and reports `undetermined` when a fragment could not be resolved |
| `policyRefs.operations` | `[]`, always | Operation policies were captured but never linked, so an asset with operation-level policy looked like it had none |
| Subscription scope | `level: "service"` | An unparseable scope fell back to the *broadest* access level, over-reporting what a key grants. Unrecognized scopes are now `unknown` |
| MCP upstream transport | `transport: null` | Inferred from an endpoint's key name — APIM leaves `transportType` null on every instance seen — and null read as "no transport configured". Now carries `transportBasis.status` of `declared`, `inferred`, or `undetermined` |
| Backend references | `referencedBy: {apis: [], policies: []}` | A whole-value match over attributes only. A backend id built inside a policy expression was invisible, so an empty result looked like proof a backend was orphaned. Now scans text and expressions too, and carries a caveat saying an empty result is weak evidence, not proof |
| Backends not treated as providers | nothing at all | `excludedApis` proved API coverage; backends had no equivalent, so a model backend on an unrecognized host was simply absent. `excludedBackends` now records every skip with its reason and which assets use it |

The same audit removed a dead `policy.controls()` helper that nothing called.

#### Backend roles are declared, not guessed

The sharpest case of the rule. An Azure AI Content Safety endpoint sits on
`*.cognitiveservices.azure.com` and is, by host alone, indistinguishable from a Foundry model host
— so it was being reported as a **model provider** with `models: "empty"`, which reads as "a
Foundry account with no deployments yet" rather than "this is not a model provider at all". A
migration agent would have created a provider for it.

The answer was already in the configuration: `<llm-content-safety backend-id="AI-CS-…">` *declares*
what that backend is for. Policy-declared roles now outrank the host heuristic.

| Policy element | Attribute | Role | Model provider? |
| --- | --- | --- | --- |
| `llm-content-safety`, `azure-openai-content-safety` | `backend-id` | `contentSafety` | No — excluded, with the reason recorded |
| `llm-semantic-cache-lookup`, `azure-openai-semantic-cache-lookup` | `embeddings-backend-id` | `embeddings` | Yes — an embeddings model is still a model |
| `set-backend-service` | `backend-id` | `routing` | Covered by `routing.targets` |

A backend whose declared roles are *only* non-model-serving is skipped and listed in
`excludedBackends` with `reason: "declaredNonModelRole"` and the policy paths that said so. An
attribute holding an expression or a named-value reference is not treated as a backend name.

Each asset also carries `supportingBackends`: the backends it depends on for something other than
serving the model. Content safety is both a dependency and a gap — there is nothing to recreate it
with on a typed AI Gateway — so making the dependency explicit matters more than usual.

That entry is careful about its own completeness, too. `llm-content-safety` keeps its thresholds in
a `<categories>` child element, not in attributes, so the entry exposes `attributes` (never
"settings"), lists `childElements`, sets `configurationComplete: false`, and points at
`fullConfigurationAt` — the policy document and element path where the whole thing can be read.

### Policy capture

Feasibility is decided almost entirely by policy, so `collect` keeps both representations: the raw
XML at every scope it reads (global, product, API, operation, fragment, workspace) and a normalized
element list — one record per element, with its section, path, attributes, named-value references,
and policy expressions.

Deliberately, **no mapping verdict is computed here.** Classification against AI Gateway belongs to
`assess` and its versioned capability map, so that a new AI Gateway release changes a data file
rather than the collector. What `collect` does guarantee:

- `include-fragment` dependencies are resolved and the fragments are captured as their own
  documents, scoped to the workspace they belong to. Two workspaces may hold a fragment of the same
  name, and they are two fragments.
- Every `@(…)`/`@{…}` expression gets a stable `expr:<hash>` id, its `context.*` references, and its
  source — the single strongest predictor of a non-portable policy.
- Elements the tool has never heard of get `family: "other"` rather than being dropped.

---

## The secret contract

**No secret value is ever written to an output file, and `collect` never reads one.**

Instead, every credential in APIM becomes a `secretRef` carrying what it is, what consumes it,
whether an automated migration can retrieve it, and the exact call that retrieves it:

```json
{
  "id": "secret:namedValue/openai-api-key-LLM",
  "class": "apimNamedValue",
  "storage": "apimEncrypted",
  "description": "APIM named value 'openai-api-key-LLM'",
  "usedBy": ["backend:openai-openai-endpoint"],
  "retrievable": true,
  "resolution": {
    "method": "armAction",
    "request": { "httpMethod": "POST", "url": "https://management.azure.com/…/namedValues/openai-api-key-LLM/listValue?api-version=2025-09-01-preview" },
    "command": "az rest --method post --url \"…/listValue?api-version=2025-09-01-preview\" --query \"value\" --output tsv",
    "valuePath": "$.value",
    "permissions": ["Microsoft.ApiManagement/service/namedValues/listValue/action"]
  }
}
```

An executing agent resolves these just in time, injects the value into the target's ARM body, and
discards it. The inventory stays safe to commit, diff, and paste into a review.

| Where APIM keeps it | `class` | Retrieval |
| --- | --- | --- |
| Named value, secret | `apimNamedValue` | `POST …/namedValues/{n}/listValue` |
| Named value, Key Vault–backed | `apimNamedValue` | Same, plus an `alternateResolution` reading the vault directly — prefer re-pointing the target at the same secret |
| Literal key on a backend's header/query credentials | `apimBackendInlineCredential` | `GET` the backend and read the field; flagged for rotation |
| Literal key hard-coded in policy XML | `apimPolicyInlineLiteral` | `GET` the policy and XPath to it; flagged for rotation |
| Inbound subscription key | `apimSubscriptionKey` | `POST …/subscriptions/{s}/listSecrets` — but see the gap below |
| Client certificate in the APIM store | `apimCertificate` | **Not retrievable.** APIM does not export private keys; re-upload from source, or move it to Key Vault first |
| Credential-manager connection | `apimCredentialConnection` | **Not retrievable.** Re-authorize interactively against the target |
| Managed identity, from a backend's `credentials.managedIdentity` or an `authentication-managed-identity` policy | `azureManagedIdentity` | Nothing to move; the migration must grant the target gateway's identity the same role on the backend resource |

Two places where the live APIM contract is ahead of the published ARM schema, and where trusting
the docs would have produced a wrong inventory: a backend's `credentials.managedIdentity` (how the
portal wires a Foundry backend — reading only the documented fields reports the most common Azure
model backend as unauthenticated), and `properties.resourceId`, which APIM stores as a *management
URI* rather than a bare ARM id and which the tool normalizes.

Literals are detected by key shape (`sk-…`, `sk-ant-…`, `AKIA…`, JWTs, high-entropy blobs) and by
credential-bearing parameter names, then replaced with `<redacted:N>` before anything is written.
The heuristic errs toward redaction: a false positive costs one question, a false negative leaks a
key. Named-value references (`{{name}}`) and policy expressions are indirections, not values, and
are preserved verbatim because they are what the migration needs to resolve.

---

## How APIM concepts land on AI Gateway

This is the mapping `assess` will encode in a versioned capability map. It is the reason the
inventory is decomposed the way it is.

### Building blocks

| APIM | Azure AI Gateway | Fit |
| --- | --- | --- |
| Backend or service URL pointing at a model host | `modelProviders` (`kind: Foundry` or `Custom`) | Direct |
| Foundry account deployment | `models` (`deployment.resourceId`, `modelName`, `modelVersion`) | Direct, resolved by `collect` |
| Backend pool `services[]` with priority and weight | `aliases.backendModels[]` with priority and weight | Close; see caveats |
| `unifiedModelApi` over N `languageModel` backends | One `alias` over N registered `models` | Close, except the dialect — see gap 8 |
| Backend `languageModel.{model, apiFormat}` | `models.deployment.modelName` and `supportedEndpoints` | Direct |
| Workspace | — | No equivalent. AI Gateway exposes only the implicit `default` workspace, so workspace isolation has to be redesigned |
| The callable name clients send as `model` | `aliases.aliasName` | **No source.** APIM has no alias concept, so a name must be chosen per alias — a decision, not a translation |
| MCP API, passthrough | `toolServers.endpoints[kind: "mcp"]` (`streamable`→`streamableHttp`, `sse`→`sse`) | Direct |
| MCP API, tool projection over a REST API | `toolServers.endpoints[kind: "openApi"]`, from the source API's exported contract | Workable: the plan carries the export `collect` recorded and `apply` runs it, fetches the document and sends it inline. Per-tool policies and tool name overrides do not survive, and the contract covers the whole API where APIM projects part of it — see gaps |
| MCP API, tool projection whose source API is not REST | — | **No target.** APIM exports an OpenAPI document only for an http-typed API, so there is no contract to register. The item is a `gap` and proposes keeping the server on APIM |
| MCP federation router | One `toolServers` with several endpoints | Direct |
| A2A agent API | — | No building block yet; inventoried and parked. See below |
| Products and subscription keys | `apiKeys` (gateway-wide) plus Entra RBAC | **Weak.** See gaps |
| Named values | — | No equivalent; values are inlined into target configuration |
| Policy fragments | — | **No equivalent.** The gateway has no policy composition at all: no fragments, no includes, no inheritance. A fragment is dissolved into every scope that includes it, and an item per fragment says whether the dissolution kept what it meant — see [Policy resolution](#policy-resolution) |
| Loggers and diagnostics | `telemetryExporters` | Partial |

Caveats worth catching before they bite, all from the shipped AI Gateway surface: an alias holds
**1–30** model registrations, so a larger APIM pool does not fit as one alias; alias weights are
**1–100**, so an APIM pool member with `weight: 0` (a drained backend) has no direct expression; and
replacing an alias's backend list replaces the whole pool.

### Policies

AI Gateway's native policy surface is six types — `tokenLimit`, `costLimit`, `requestRateLimit`,
`ipFilter`, `toolThreatProtection`, `agentHooks` — attached to the default workspace, an alias, a
model, or a tool server. APIM has well over a hundred. Most of the migration's real work is here.

| APIM policy | Target | Verdict |
| --- | --- | --- |
| `azure-openai-token-limit`, `llm-token-limit` | `tokenLimit` | **Native** |
| `ip-filter` | `ipFilter` | **Native** |
| `authentication-managed-identity` | Provider `authentication.kind: ManagedIdentity` | **Native** — becomes configuration, not policy |
| Backend header/query key credentials | Provider `authentication.kind: ApiKey` | **Native** |
| `rate-limit-by-key`, `rate-limit` | `requestRateLimit` | **Partial.** `counter-key` is an arbitrary C# expression in APIM; AI Gateway partitions by `identity`, `ipAddress`, both, or nothing. `@(context.Subscription.Id)` is close to `identity` but not identical |
| `azure-openai-emit-token-metric` | `telemetryExporters` | **Partial.** Custom dimensions do not carry over one-for-one |
| `validate-jwt`, `validate-azure-ad-token` | Gateway Entra auth plus data-plane RBAC | **Partial.** Issuer and audience validation is covered; gating on custom claims or app roles is not |
| Per-tool policy on `apis/{id}/tools` | `allowList` / `blocked`, or `agentHooks` | **Partial.** Static allow/deny translates; per-tool logic needs a callback |
| `quota`, `quota-by-key` | — | **Gap.** `costLimit` is a dollar budget, not a call quota |
| `azure-openai-semantic-cache-*`, `llm-semantic-cache-*` | — | **Gap** |
| `azure-openai-content-safety`, `llm-content-safety` | — | **Gap.** Azure AI Gateway currently has no equivalent Content Safety policy. The policy also depends on a separate Content Safety backend, surfaced as a `supportingBackends` dependency |
| Transformations: `set-body`, `set-header`, `rewrite-uri`, `json-to-xml` | — | **Gap.** No request/response rewriting |
| `send-request`, `return-response`, custom `@{…}` expressions | — | **Gap.** `agentHooks` is the nearest mechanism, and only for tool traffic |
| `authentication-basic`, `authentication-certificate`, `get-authorization-context` | Provider `authentication` | **Handled** by the model provider item, which raises the gap: `model-provider create/update` exposes no basic credential, no client certificate, and no credential-manager equivalent, so the provider is a gap rather than a registration and no authentication object is emitted for it. Where the asset has no model provider — an MCP server reaching its upstream over mTLS — nothing carries it and the decision is raised on the element instead |
| `check-header`, `validate-client-certificate` | — | **Gap.** Caller authentication is Entra auth plus RBAC, or an API key. A gate on a shared header secret or a client certificate is neither |
| `emit-metric`, `log-to-eventhub` | — | **Gap.** `telemetry-exporter create` takes a kind and an endpoint, not a metric to emit or a sink to write to |
| `set-service-url` | — | **Gap.** An alias backend pool holds backends the gateway knows; overriding the URL outright names no backend |
| `mcp-server` | `mcp create` | **Handled.** Collected as an MCP asset from the API that carries it, and registered by the MCP server item |
| `validate-mcp-request` | — | **Gap.** `mcp create` registers a server, its endpoints and its versions; guarding a tool call on the way through is not part of that surface |
| `cors`, `trace`, correlation headers | — | **Not applicable** |
| Anything else APIM ships | — | **Gap, blocking.** Reported rather than assumed harmless — see below |
| — | `costLimit` | AI Gateway capability with no APIM source; an upgrade, not a gap |

**Every rule that applies, applies.** Matching does not stop at the first rule that fits: every rule
whose predicates hold is collected, and what they say is added up. A rule that pins nothing about a
field makes no claim about it and is not narrowed by it, which is what lets the general rule and the
specific one both be right about one subject. First-match could not express that and emulated it by
ordering, so a rule's correctness depended on which other rules existed and where they sat in the
file — the catalogue rule could not answer for a provider a narrower rule also named, not because it
disagreed but because it had declined to mention a field, and omission was read as a negative claim.
What several rules say together is decided in one place rather than by whichever ones happen to
ship: `notApplicable` is plumbing and is dropped before the verdicts are counted, one survivor wins,
and disagreement is `partial`, because "this maps" and "some property of it does not" are both true
and together they describe native support with gaps. A combined proposal takes the most
conservative of them, on the principle that a decision assembled from several rules should not be
bolder than any single rule that made it, and the item names the rules that contributed.

**Nothing is dropped for want of a rule.** Two rules answer only for a subject no ordinary rule
matched: one for an element carrying a policy expression, and a terminal one that answers for
everything else. So an element this catalog has never heard of reaches the plan as a blocking
decision instead of being discarded where it was classified. That hole was real: ten elements
matched no rule at all, three of them carrying backend credentials, and because an element
containing an expression at least reached the expression rule, the policies that vanished most
completely were the simplest ones.

The net is not allowed to become the mapping. `compile` holds every element in `policy.FAMILIES` —
the vocabulary the collector classifies against — to a rule of its own or a rule for its family, and
fails naming any that are left to the terminal rule. What legitimately reaches it is counted on the
plan under `policyCoverage`, which accounts for every element walked under exactly one disposition
and sums them, so a reader can check the planner against the inventory rather than trust it.

### Policy resolution

Which policy governs which API is one question with one answer, in
`policy.PolicyGraph`. `collect` asks it to decide what authenticates a backend; `plan` asks it to
decide what a policy item covers. Asking it two ways is how two answers drift, and they had: the
collector resolved fragments and folded in the product and global policy but never the workspace,
and the planner turned a scope level back into the APIs under it and could not answer for a fragment
or an operation at all.

Nothing is re-derived to answer it. `include-fragment` and `base` are already elements in the
inventory, each with its section and its path, so inclusion and inheritance are read rather than
inferred:

- **A fragment** is spliced in at the site that included it, transitively and guarding against the
  cycle APIM will store but never run. Its elements have no section of their own — a fragment has no
  `inbound` wrapper — so they take the include site's, and a fragment pulled in under a `choose` is
  conditional however unconditionally its body reads.
- **`<base />`** decides inheritance. A parent scope's section runs only where the child asks for it,
  so an API that overrides its `inbound` does not inherit the global policy however globally that
  policy is written. A scope with no policy of its own inherits, because APIM's default template is
  `<base />` in all four sections. An omission is recorded, not merely acted on.
- **Workspace, product and operation** are the rest of the chain. Every scope comparison is keyed on
  the workspace-qualified name, so `finance/shared` and `hr/shared` are two APIs.
- **A `fragment-id`** is matched without regard to case, because APIM resource names do not
  distinguish it and the attribute is typed by hand. One naming no collected fragment is reported as
  a blocking gap that cannot be accepted as a loss: nobody has read it, so nobody can say what
  accepting it costs.

- **A product** is an alternative context, not a link in the chain: which one applies depends on the
  subscription a call arrived on. Each is resolved independently and the results unioned, alongside
  the chain with no product in it, so one product's section without `<base />` cannot suppress a
  sibling's policy or the global policy behind it.
- **An operation** is a scope of its own. Where every operation of an API carries a policy, each is
  resolved through the whole chain and the API's own resolution is not added — an operation that
  omits `<base />` overrides it, and no request arrives anywhere else.

Everything is asked in that one direction. The reverse question — *which scopes include this
fragment* — is deliberately not answered, because it can only be answered from the references
written in the documents, and a reference is not an arrival: one on an API nobody is migrating, or
in a policy every migrated API overrides, names a fragment that governs nothing here.

A policy item's members therefore carry three things: where the element is written, which scope
pulled it in, and what it governs. The second is what makes extracting a policy into a fragment
change nothing — a fragment is never a scope, so "is this the API's own policy" has to be asked of
the include site. The third is what makes a settled decision notice an API joining the fragment it
was settled against.

### Known structural gaps

These are not policy details; they change what a migration *means*, and each one should surface as
an explicit question to the operator.

1. **Inbound authorization is scoped differently.** APIM subscription keys are scoped to a product,
   an API, or the whole service. AI Gateway API keys are gateway-wide. There is no import path for
   a key's value either, so every caller is re-keyed. A per-API or per-product authorization model
   has to be redesigned around Entra identities and RBAC.
2. **A passthrough MCP server has no stored tool list.** APIM proxies `tools/list` to the upstream
   server. An AI Gateway `allowList`/`blocked` needs real tool names, so they must be enumerated at
   runtime first. `collect` marks these `toolDiscovery.status: "runtimeOnly"` rather than reporting
   zero tools as if that were the answer.
3. **A projected tool server inherits the whole API.** APIM projects the operations an operator
   chose, one tool each; the OpenAPI contract the target registers is of the API. So a migrated
   server can offer tools APIM is not offering today — a widening, and the kind nobody notices,
   because everything that worked still works. The item says how many operations against how many
   tools. The target narrows it back with `allowList`, and the plan composes none: how the gateway
   names a tool it derives from an OpenAPI operation is not established here, and an allow list
   written against the wrong names would block every tool rather than the surplus.
4. **Aliases have to be named.** The callable model name is a new decision for every alias.
5. **A2A has no target.** Inventoried now so the gap is explicit and the configuration survives.
   An A2A API is unusual in where it keeps things: `backendId` and `serviceUrl` are both null, and
   the upstream lives in `jsonRpcProperties.BackendUrl` — returned with PascalCase keys, unlike the
   rest of the contract, so the collector reads both casings. A Foundry-hosted agent's endpoint
   (`…/api/projects/<project>/agents/<agent>/endpoint/protocols/a2a/`) is decomposed into its
   project, agent id, and the ARM account behind it. The agent card is captured as a *location*:
   APIM stores its URL, never its content, so the card's skills and security schemes are a runtime
   fetch — the same `runtimeOnly` treatment a passthrough MCP server's tool list gets.
6. **Client certificates and credential-manager connections cannot be exported.** They are
   re-provisioning work, not migration work, and the plan must say so up front.
7. **Policy expressions are the real portability boundary.** Any `@(…)` doing more than reading a
   well-known `context` property is almost certainly a gap; the inventory extracts them all.
8. **Format translation has no equivalent.** A unified model API accepts one dialect and calls
   another — OpenAI `/chat/completions` in, `anthropic-messages` out — and APIM translates between
   them. AI Gateway routes protocol-natively: an alias publishes its model at the model's own
   endpoint, so the same Anthropic model is reached at `/v1/messages`. The consequence lands on
   *callers*: they either move to the backend dialect or keep a translating layer in front of the
   gateway. The two sides of that comparison are not equally solid, and the inventory says so —
   see below.
9. **Workspaces do not exist on the target.** AI Gateway configures the implicit `default`
   workspace only. An APIM workspace with `serveOn: workspaceAndDefault` also publishes through the
   service's default hostname, so both the isolation boundary and the routing need a decision.

---

## Output shape

Three regions, and which one a thing is in says what kind of claim it is. **`apim`** is what APIM
has, under APIM's own name for it — a rule in `capabilities/rules.json` selects from here, so the
path a rule names is a path through the service's object graph. **`assets`** is what this tool
concluded about it. **`collection`** is about the run that read it.

Ids are derived from ARM identity and are stable across runs, so a re-collection of an unchanged
service diffs cleanly.

```jsonc
{
  "schemaVersion": "1.0",
  "kind": "apimAiInventory",
  "generator":  { "name": "migrate-apim", "version": "0.1.0", "command": "collect" },
  "collection": { "apiVersions": {...}, "coverage": [...], "warnings": [...] },
  "service":    { "resourceId": "...", "sku": {...}, "identity": {...}, "virtualNetworkType": "..." },
  "workspaces": [ { "name": "finance", "serveOn": "workspaceAndDefault", "collected": true } ],

  "apim": {
    "workspaces": [ { "name": "finance", "serveOn": "workspaceAndDefault", "collected": true } ],
    "apis":       [ /* EVERY API: APIM's own fields, plus what this tool made of each */ ],
    "backends": [...], "namedValues": [...], "policyFragments": [...],
    "products": [...], "subscriptions": [...], "certificates": [...],
    "authorizationServers": [...], "openidConnectProviders": [...],
    "authorizationProviders": [...], "loggers": [...], "diagnostics": [...],
    "policies": [ /* one per scope: raw XML + normalized elements + expressions */ ]
  },

  "assets": {
    "modelProviders": [ /* upstream endpoints + resolved Foundry deployments + referencedBy */ ],
    "models":         [ /* APIM APIs publishing inference: provider, routing, models, endpoints */ ],
    "mcpServers":     [ /* pattern, upstream, tools, toolDiscovery, openApiSources */ ],
    "agents":         [ /* a2aProperties, agent card, jsonRpcProperties */ ]
  },
  "excludedApis":      [ /* every API not inventoried, with its reason and signals */ ],
  "excludedBackends":  [ /* every backend not treated as a model provider, with its reason */ ],
  "foundryAccounts":   [ /* Microsoft.CognitiveServices, not APIM -- so not under `apim` */ ],

  "secrets":  [ /* every secretRef, referenced by id from the tables above */ ]
}
```

`collection.coverage` records one entry per control-plane read — collection, scope, status, count,
error. Completeness is provable rather than assumed, which matters when a migration decision rests
on "there are no other model APIs".

The schema is [`schemas/inventory.schema.json`](schemas/inventory.schema.json). `migrate-apim
validate` checks against it with `jsonschema` when installed, and falls back to a structural check
otherwise.

---

## Resolving a model catalogue

`collect` never reads a secret, so a provider that only exposes its models over an authenticated
endpoint comes back `unresolved`. `resolve-models` is the one step that touches a credential, which
is why it is separate and opt-in:

```bash
migrate-apim resolve-models --inventory inventory.json                       # reports what it would do
migrate-apim resolve-models --inventory inventory.json --allow-secret-use all
```

The credential is resolved in memory by replaying the retrieval recipe the inventory already
recorded — as a request, not as the recorded shell command, so the value never reaches a command
line where process arguments would expose it. It is used for one GET and dropped. It is never
written to the inventory, a file, or a log.

Knowing an upstream speaks the OpenAI protocol is also knowing its model list is one GET away, so
APIM's import naming (`*-openai-endpoint`) sets `discoverySource: "modelsEndpoint"` and the plan
proposes `resolve-models` rather than asking an operator to type model names the tool can fetch.
An endpoint that already carries its version prefix is not doubled: `.../openai/v1` becomes
`.../openai/v1/models`, not `.../openai/v1/v1/models`.

Resolving closes a question without opening new ones. A catalogue of fifty models produces fifty
model registrations and **one** naming decision, because the alias names batch with a per-model
default.

## Networking

Reaching a backend depends on how the source reaches it today, so the inventory records the
source's reachability: VNet type, public network access, the injected subnet, NAT gateway state,
and private endpoint connections.

What it deliberately does **not** do is offer that subnet for reuse. A typed gateway requires a
subnet delegated to `Microsoft.App/environments`; APIM injects into a subnet with its own
delegation, so the two cannot share one. A VNet-integrated source therefore produces a blocking
`translate` item and a `prereq:subnet` entry asking an administrator for a new delegated subnet in
the same region, rather than a plan that looks executable and fails at the first private backend.

## Saving and resuming

The plan file **is** the saved state. There is nothing else to persist: every decision lives on the
item it settles, so a later session picks up by pointing at the same file.

```bash
migrate-apim plan --inventory inventory.json -o plan.json --target <gateway-resource-id>
# ... days later, possibly a different session or machine ...
migrate-apim plan --inventory inventory.json -o plan.json     # adaptations preserved, target remembered
```

`--target` records where the plan deploys to and is sticky, so a resumed session does not have to be
told the destination again.

Two things a resume must never do quietly, both of which it now reports:

- **An item whose source facts changed** comes back as `stale`, keeping its prior decision and
  saying what moved.
- **A decision whose item no longer exists** — usually because a tool change altered an item's shape
  — is listed under `orphanedDecisions` with its value, rather than disappearing and being re-asked
  as though it had never been settled. This is not hypothetical: batching alias naming orphaned five
  real decisions from a trial run, and the first version of the merge dropped them without a word.

## Listing an MCP server's tools

APIM stores no tool names for a passthrough server -- it proxies `tools/list` to the upstream -- so
the only way to know them is to ask at runtime. `discover-tools` is the MCP counterpart of
`resolve-models`: opt-in, credential-aware, and explicit about which route it took.

```bash
migrate-apim discover-tools --inventory inventory.json                        # reports what it would do
migrate-apim discover-tools --inventory inventory.json --allow-secret-use all
```

**The route changes the answer**, so it is recorded rather than assumed:

| Route | What the list means | Recorded as |
| --- | --- | --- |
| Through the APIM gateway | What callers actually see, because the API's policies ran | `policiesApplied: true` |
| Directly at the upstream | Policies were bypassed, so it can be broader than the gateway exposes | `policiesApplied: false` |

`auto` prefers the gateway and falls back. A list obtained by bypassing policy does **not** settle
the question: the plan raises a decision saying APIM may be withholding some of those tools today,
because federating them all would widen what callers can reach.

Observed across the live instances, all three outcomes occur: a public server listed cleanly through
the gateway; an Entra-claim-gated API that refused at the gateway and listed from the upstream with
the caveat recorded; and one that refused on both routes and is reported as failed with both
reasons, never as zero tools.

The client speaks streamable HTTP, reads replies as either JSON or SSE, follows 307/308 with the
method and body intact (a missing trailing slash is the common cause), and carries the
`Mcp-Session-Id` from `initialize` with the `notifications/initialized` acknowledgement -- a
stateful server rejects everything after the handshake without them.

## The plan

`plan` matches the inventory against a **capability inventory** — `capabilities/aigateway-<version>.json`,
a curated table of what `az aigateway` can actually do, pinned to a CLI revision, plus
`capabilities/rules.json` mapping source shapes to target capabilities. A new AI Gateway release is
a data change, not a code change. With `--probe-cli`, the declared table is reconciled against the
installed extension, so a capability the docs promise but the local CLI does not expose is reported
`unavailable` instead of being planned against.

"Curated" is doing real work in that sentence, and it used to be doing it unsupervised: a curated
table can name a command that exists in no release, and a rule can match on a field no collector
emits. Both happened. `migrate-apim compile` is the check — it compiles the catalog against
`capabilities/cli-surface-<version>.json`, a record of what one released wheel really offers, and
every rule against the planner's registered selection sites. It needs no `az` and no network, so it
runs on every change; `scripts/azcli_aigw_export.py` refreshes the snapshot when the CLI moves. See
[ARCHITECTURE.md](ARCHITECTURE.md#compilation).

`--probe-cli` answers a different question and still earns its keep: `compile` asks whether the
catalog is true of the release it claims, while `--probe-cli` asks what *this operator's* install
can do right now, which may be older.

Each item is one source aspect and what becomes of it:

```jsonc
{
  "id": "item:model/a2a-intent-fdry-9a73/surface",
  "source": {"assetId": "model:a2a-intent-fdry-9a73", "aspect": "publishedSurface"},
  "status": "needs-decision",     // ready | needs-decision | adapted | excluded | stale
  "kind": "choose",
  "proposal": "split",
  "rationale": "7 of 50 operations move. No target for: threads x17, … No model behind this API serves: embeddings x1.",
  "options": [
    {"value": "split", "consequence": "Inference moves; 43 operations stay on APIM."},
    {"value": "inference-only", "consequence": "Inference moves and the rest is dropped; those callers break."}
  ],
  "target": {"capability": "alias.create", "objects": [ /* pre-shaped az inputs */ ]},
  "blocking": true
}
```

**How an item is answered.** `kind` is `choose` -- pick one of `options` -- or `supply`, where the
answer carries data the plan reads back: the models to register, a name per model. That binary is
what an agent or a UI has to act on, because it decides whether to render a picker or a form, and it
is what `shapeDigest` invalidates a settled answer on. It replaces seven labels (`reduce-surface`,
`translate`, `accept-loss`, `enumerate`, `name`, `scope`, `collapse`) of which six meant "pick one of
`options`" and differed only in what they were called. Which question an item asks is
`source.aspect`, where it always was.

**"Can this be migrated?" has three negative answers, and the plan distinguishes them.** The target
cannot do it — a `gap` verdict and a loss decision. The installed CLI cannot author it —
`capabilityUnavailable`, a local-tooling limit the operator fixes by upgrading the extension. Or
**this tool has no builder for it**: the gateway supports the mapping, `az aigateway` exposes the
command, and `apply` still runs no step. That last one is `appliedByHand` on the item, naming the
phase it would have belonged to and the command that does it:

```jsonc
"appliedByHand": {
  "phase": "policies",
  "command": "az aigateway model policy set",
  "reason": "migrate-apim has no builder for this capability."
}
```

Nothing carries it today — every capability the planner maps is built — and the machinery stays
because the target grows faster than this tool does. When something does, it is said on the item,
in the plan summary under **Applied by hand** rather than counted as ready to execute, on an
unsettled item's rationale while the decision is still open (choosing counter semantics for a
policy nobody will author is wasted work), and again by `apply` as a `by hand` phase. One predicate
produces all four, because the plan counting an item as ready while a phase ran no step for it is
exactly how this went unnoticed once: the migration ended, the policies were not there, and nothing
in the run had said so.

**A fourth case, and the quietest.** A decision can commit to work whose facts the answer does not
carry — `compensate` on a metrics policy means "send them elsewhere", and nowhere in APIM says
where, because its own sink is a logger on the service rather than part of the policy. Settled and
left at that, no exporter is created and the phase reports nothing amiss. That is `needsFact` on
the item, naming what is missing and the shape of the answer.

No item ever asks who a provider is or what protocol it speaks. If either cannot be identified,
that is a collector gap to fix — see the governing rule below.

**Batching.** Policy elements deciding the same thing the same way merge into one item, so three
identical `rate-limit-by-key` policies are one decision about partitioning, not three. Which
attributes make two policies different is declared per rule (`batchOn`), so two token limits with
different ceilings but the same counter key stay one item.

### What counts as a question

> **An item needs a human only when the target cannot do something, or when the answer exists only
> in a caller's head. If the answer is derivable from APIM configuration, it is a collector bug, not
> a question.**

The same discipline as the inference rule above, one level up, and easy to violate by accident.
Asking "which provider is `meta-ai`?" looks like diligence, but APIM already answered: its backend
is named `meta-ai-openai-endpoint`, and the import wizard writes `-openai-endpoint` for
OpenAI-protocol upstreams and `-ai-endpoint` for Foundry. The collector reads that now.

Two consequences in the output: an item carrying `rulesGap` means the mapping rules were incomplete
and offered generic options — fix the rules rather than asking. And an item with `cannotAccept: true`
is an unknown from a failed read; it cannot be closed by accepting a loss, and the schema rejects
the attempt.

`summary <plan> --item <item>` and `--unsettled` are the per-item view: the question, what each
option costs, the proposal, whether it is blocking, and the evidence behind it. Name the item by
its id or by the `asset/aspect` label the plan view prints, or by any fragment of either that names
exactly one — `--item set-header` reaches `item:policy/da79943af481`, whose id is a hash of the
element and the rule that answered it and appears in no view you read before asking. A fragment
naming several is refused, with each match given by id and by label so the next ask can pick one.
They mark the flags that
say the item is not the decision it looks like — `not a question` for `rulesGap`, `cannotAccept` and
an item named in `plannerGaps`, `ask it differently` for `evidence.targetSupports` and
`appliedByHand`. Mistaking one of those for an operator decision buries engineering work under an
answer, which is the whole reason they are separated on the item at all.

```
item:telemetry/destination
  status       needs-decision
  asks         telemetry/destination -- choose one of the options below
  maps to      partial -> telemetry.create
  why          Something here is configured to report telemetry, but nothing names an Application Insights
               resource: an `azureMonitor` logger reports through the service's diagnostic settings, and an
               `emit-token-metric` policy names no sink of its own. Neither is a component an OTLP endpoint can
               be enabled on, and that endpoint is the only surface the gateway's exporter can reach, so there
               is nothing here to reuse. The gateway's own metrics are what the migration produces unless an
               Application Insights resource is created for it.
  options
    - new-appinsights -- Create an Application Insights resource with the OTLP endpoint enabled,
      for the gateway alone. With nothing to reuse it is the only way gateway telemetry reaches
      Application Insights at all, and nothing that exists today reports into it.
    - gateway-metrics-only (proposed) -- No exporter. The gateway's own metrics are the only
      telemetry, and nothing reports into Application Insights -- which is already the case here.
    - retain-in-apim -- Keep this workload on APIM, reporting wherever its loggers reach today.
  limits
    - Reviewed ApplicationInsights connectionString input only; OpenTelemetry/free-form telemetry
      fields lack a reviewed child schema. Runtime-only credentials, explicit payload capture, and
      existing external telemetry resources.
  evidence
    {
      "apimLoggers": [
        {
          "loggerType": "azureMonitor",
          "name": "azuremonitor",
          "resourceId": null
        }
      ],
      "appInsightsComponentIds": [],
      "reportsToAppInsights": false
    }
```

Evidence is never truncated, because cutting it is what sends somebody back to a one-liner. Both
views end with the planner gaps and the orphaned decisions, since an unsettled view that omitted
them would read as permission to apply while a gap blocks it. `target.objects` is deliberately
absent: `apply --phase` prints those verbatim beside the command that will run them, at the point
they matter, and repeating them here would double the view for a reader who is deciding rather than
executing.

### The dominant decision

A live AI Gateway publishes exactly four inference routes:

```
/openai/v1/chat/completions   /openai/v1/responses
/openai/v1/embeddings         /v1/messages
```

A real Azure OpenAI import publishes far more. On `a2a-intent-fdry-9a73`, 50 operations reduce to 7:
17 thread operations, 16 vector-store, 5 assistants, 3 audio, 1 images and 1 legacy completions have
no target at all. So the first question about a model API is not how to map it but **how much of it
can move** — and `split` keeps the rest on APIM rather than dropping it.

A route in that list is necessary and not sufficient: a model behind the API still has to serve it.
The two readings are separate, so the plan keeps them separate — each left-behind group carries the
reason it stays, `noTargetRoute` or `noModelServes`, and `evidence.surface.servedRoutes` names what
the deployments declared. An APIM embeddings operation over a `gpt-5-mini` deployment is the second
kind: `/openai/v1/embeddings` is publishable, `gpt-5-mini` serves chat completions and responses, and
counting the route alone reported the operation as migrating when nothing would serve it. Where
nothing survives both readings there is no inference to split off, and the proposal is
`retain-in-apim` rather than a `split` naming a half that does not exist.

### Translating conditional backend selection

When a model API has planned aliases and a `set-backend-service` policy chooses a backend
by expression or under a `choose`, its routing item offers `translate-to-cel` alongside
`accept`, `compensate`, and `retain-in-apim`. `summary --item <id>` shows
`evidence.celRouting`: the selected backend at each policy site, enclosing branches in APIM
order (including branches without a backend selection), collected expression text and IDs,
and the planned alias backends.

The agent drafts the conditions and the operator approves them. Record only `status: "adapted"`
and `decision` on the item, then re-run `plan`. For example, for a single alias with two backends:

```json
{
  "value": "translate-to-cel",
  "sourceExpressionIds": ["expr:<copy the id from the routing evidence>"],
  "assumptions": "The first x-workload header value is the APIM routing input.",
  "overlapAndFallthrough": "The west condition is the negation of east, including a missing header.",
  "conditions": [
    {"routingName": "chat", "providerName": "east", "modelName": "chat", "when": "@cel('x-workload' in request.headers && request.headers['x-workload'][0] == 'research')"},
    {"routingName": "chat", "providerName": "west", "modelName": "chat", "when": "@cel(!('x-workload' in request.headers && request.headers['x-workload'][0] == 'research'))"}
  ]
}
```

Use the exact alias and backend names shown in the evidence. Cite every current routing expression
and include an entry for every backend; `when: null` explicitly means always eligible. APIM
`choose` takes the first matching branch, whereas the gateway can keep multiple backends eligible,
or none. If you use an unconditional fallback, explain how the planned priorities keep it from
competing with a matching branch. Do not include credentials in a proposal. If the inventory has
only redacted or truncated source, the tool does not accept a translation.

The planner checks proposal structure and source coverage offline, not CEL syntax, result type,
or behavioral equivalence. Changes to the routing evidence reopen the decision as stale; review
and adapt it again. Preflight requires an installed CLI that can write conditions. Apply compares
the saved conditions on read-back; that does not verify traffic routing. Rehearse the aliases
phase and validate representative overlapping, missing-input, and fallback requests before cutover.

## Applying the plan

Use [Microsoft Entra ID for runtime callers](https://ai.gateway.azure.com/docs/security/authenticate-entra),
with `access/subscriptions` settled on `entra-rbac`. Supply the caller object IDs, principal types, and
least-privilege alias/tool-server scopes through `prereq:caller-rbac`. A shared APIM subscription doesn't identify
those principals. Grant **AI Gateway Models User** on each required alias and **AI Gateway Tools User** on each
required server. Apps request `https://ai.gateway.azure.com/.default` through a refreshing token provider;
delegated CLI callers request `https://ai.gateway.azure.com/Data.All`.

Complete every configuration phase. Verify caller cutover separately with authorized requests and denial outside
the assigned scopes; completed configuration phases do not prove that clients have switched authentication.

> [!WARNING]
> **Legacy API-key plans:** inspect `migrate-apim summary plan.json --item access/subscriptions` before execution.
> Older plans can target APIM's built-in all-access subscription as a key named `master`. Use a tool version
> that excludes that subscription from API-key targets and generate a new plan. If unavailable, stop and contact
> the migration-tool owners. Never recreate `master`, remove its target by hand, or skip/resume around
> a phase. Every phase must complete.

**API-key clients:** a gateway **Owner** must enable key-based access and acknowledge the static-key risks before
any key-creating migration variant runs. Phase 2's gateway-level `properties.disableLocalAuth` disables all key
authentication by default on new gateways; it is not a switch for one key. The current API and CLI cannot express
the toggle, so this tool does not enable it. Prefer the Entra path above rather than attempting an unavailable
property or flag. Phase 2 default-disabled validation is pending product availability.

```bash
migrate-apim apply --plan plan.json --inventory inventory.json --preflight
migrate-apim apply --plan plan.json --inventory inventory.json --next-phase            # rehearsal
migrate-apim apply --plan plan.json --inventory inventory.json --next-phase --execute  # writes
migrate-apim apply --plan plan.json --inventory inventory.json --status
```

**Migration is additive. Nothing is ever removed from APIM.** Every operation provisions into the
gateway, so a half-finished run leaves a partially built gateway and a source still serving exactly
as before. Retiring anything from APIM is the operator's decision after validating the new gateway;
this tool does not do it and will not offer to.

**A run is a rehearsal unless you pass `--execute`.** The rehearsal prints the exact command each
step would run, so the whole sequence can be reviewed before anything is written. It is printed to
be *reviewed*, which takes two things a bare `' '.join(argv)` does not give:

- **Quoted to be pasted.** Every command is handed to `az` as a list and never goes through a
  shell, so an argument with a space in it runs correctly and used to *display* as two words —
  `--location Sweden Central`, which `az` reads as a stray positional. `--backend-model
  {resource-id:…,priority:0}` was worse: bash brace-expands it into two arguments before `az` sees
  either. `shlex.quote` is applied per word, so the common case stays bare.
- **The payload shown, the credential not.** A builder that writes a structured argument to a
  0600 temporary file leaves the command reading `--foundry @<tempfile>`, and the endpoint, the
  resource ids and the authentication mode are all in that file. The rehearsal prints it under the
  command. A provider endpoint that kept APIM's `/openai` suffix — and would have 404'd every
  inference call — sat behind one of these through a whole rehearsal.

What is printed is the builder's own payload, taken before credentials are resolved: a
`$secretRef` shows as the reference id, which says *which* credential is wired in without saying
what it is, a field whose name makes it a credential whatever it looks like (`connectionString`)
is redacted, and every other string goes through the same literal-secret detector that keeps one
out of the inventory. The resolved value exists only on an `--execute` run, only between the
resolution and the file, and is not reachable from the display. Payloads are printed and never
journalled — printing is bounded by the run that prints it, a file is not — and only on a
rehearsal: after `--execute` has written, a payload is a disclosure in exchange for a review
nobody can still act on.

A rehearsal **makes no history**. It records only that it happened, and `--execute` refuses a phase
that has not been rehearsed (`--skip-rehearsal` overrides). An earlier version recorded a rehearsed
phase as `complete`, so the documented rehearse-then-execute workflow skipped the gateway phase and
built on a gateway that was never created.

Phase completeness is **derived from verified steps, never stored**. A claim that can be checked is
checked, so a journal carrying a stale or wrong phase status repairs itself on the next read.

### Preflight

There is no transaction across steps, so the cost of finding a problem halfway is a half-built
gateway. `--preflight` refuses while any of these stands: the plan names no target; an item still
needs a decision; a settled decision has been orphaned; a referenced credential is missing or not
mechanically retrievable; the plan describes work it cannot itself produce; a step names a provider
nothing in the plan registers; an object the planner marked as not fully configurable would become a
step; or a `Microsoft.ApiManagement/service` shares the target's name, which matters because several
CLI commands dispatch by name without `--ids`. Manual prerequisites are raised as notes and
acknowledged with `--acknowledge <id>`. Key opt-in also raises `keyAccessUnverified`: the current
API/CLI cannot establish gateway-wide key-based access state. Earlier configuration phases can
run, but execution of the entire `keys` phase is gated on Owner confirmation recorded through
`prereq:key-based-access`. This is not a live check, and key metadata is not evidence that access
is enabled. See the [key opt-in requirements](#what-the-last-two-phases-apply) before acknowledging.

**The prerequisite note is the list as it stands**, not the list as it was planned: outstanding
ones first, acknowledged ones kept below them so what the migration depended on stays on the
record, and each one preflight can read marked with what the read found. It used to print the same
line every time, so an operator who granted a role, read it back and recorded it got an identical
preflight and had to open the journal to see that the flag had done anything.

**`--acknowledge` records wherever it is passed** — on its own, or alongside any other flag. It is
state and not a mode, and it used to be saved only on the paths that happened to write the journal
afterwards, which made `--preflight` a workaround people had to be told to type. It prints what it
recorded and what is left, acknowledging twice reports rather than duplicates, and an id the plan
does not raise is refused: recorded, it would be an acknowledgement of nothing, leaving the real
prerequisite outstanding while the operator believes it is done.

That last one is the plan's own judgement, read back. `plan` records why it could not finish shaping
an object, and until `apply` consulted it the condition surfaced part-way through a phase — under a
cause the builder guessed at, with every step queued behind it skipped. It is asked of the steps a
run would perform rather than of every object in the plan, because an object no phase executes
cannot fail one, and blocking on it would stop a migration over work the operator was going to apply
by hand anyway.

### Phases

`gateway → identity → providers → models → aliases → toolServers → policies → keys`, one phase per
invocation so an operator always knows where the run is. A failed step stops its phase rather than
building on an unestablished state.

**Every `apply` run prints the whole checklist**, not just `--status`: `--preflight` prints it before
the first write, a phase prints it on entry with `>` on the phase being run, and an executed phase
prints it again once the journal has moved. One phase per invocation only reads as progress against
the other seven, and an operator — or an agent driving the tool — should not have to keep that list
by hand, because a hand-kept list drifts from the run exactly when it matters. It is derived from
the journal on every call, so it cannot.

```
Phase policies -- EXECUTING
  gateway      complete   (1 steps)
  identity     complete   (1 steps) (unconfirmed)
  providers    complete   (1 steps)
  models       pending    (1 steps) (rehearsed)
  aliases      pending    (1 steps)
  toolServers  pending    (1 steps)
> policies     pending    (1 steps)
  keys         pending    (1 steps)
```

A phase with nothing planned is not part of this migration and stays off the list, so no line ever
reads `(0 steps)`.

**A stop is handed back until it is settled, and names what else there is.** `--next-phase` returns
the first phase that is not complete, and a phase stopped on a stuck step never is — so it comes
back on every run. That is the answer it should give: re-running the phase is how a fix is
confirmed, and passing over a stop would turn it into a shrug. But nothing said so, and the repeat
read as the tool being out of moves — a lab worked the rest of its migration out by naming every
later phase to `--phase` by hand. The stop now says where else `--phase` can go:

```
Stopped in providers. The source APIM is untouched; the gateway is partially built.
--next-phase returns providers until it completes: a stopped phase is re-run to confirm a
fix, not passed over. --phase can still name the phases after it that have steps: models,
aliases, toolServers, policies. Each may name an object providers was to create, so whether
it can run before this is settled depends on whether that object is already there.
```

It stops at what is reachable and recommends none of it. That `--phase` can name `models` is a fact
about this tool; that `models` would succeed while the provider it registers against does not exist
is a claim about the gateway, which nothing in the plan answers. Nothing is printed when no later
phase has steps, because then the repeat is the whole truth.
If you explicitly run a later phase, `--next-phase` still returns the earliest unfinished phase,
not necessarily the one that just stopped.

### What the last two phases apply

**`policies` writes two different things**, because the gateway holds policy in two places. A token
limit lives on a *model registration*, so an APIM policy scoped to an API, a product or the service
is expanded at planning time into one object per model it covered — one object is one
`az aigateway model policy set`. Policies batch by counter key, so a batch can hold two limits with
different ceilings; each member keeps its own. On a real instance that was 10000/minute on one API
and 1000 on another, and shaping only the first member applied one ceiling to both.

A rate limit or an IP filter has no per-model equivalent: `az aigateway policy set-*` writes the
default workspace, of which there is one. An IP filter is also re-expressed on the way: APIM's
`allow`/`forbid` becomes the target's `Allow`/`Deny`, and its arbitrary `from`–`to` ranges become
the exact set of CIDR blocks covering them, which is all the gateway accepts. Several source policies therefore collapse into a single
baseline, and the **strictest** is proposed — never more permissive than anything the source
enforced — with every variant recorded in `collapsedFrom` on the object. Taking the first one was
as likely to pick the loosest as the tightest.

The counter itself comes from the settled decision: `identity`, `ipAddress`, `identity+ipAddress`,
or `pooled`, which is the absence of a dimension rather than a value for it. APIM partitions by an
arbitrary expression and the target does not, which is why this is a decision and not a mapping.

**What mapped is not what the policy said.** A source policy usually sets more than the target has
fields for: the bugbash `llm-token-limit` carried `token-quota=5000` over `token-quota-period=
Hourly` and `estimate-prompt-tokens=true` beside the per-minute rate, and only the rate has
anywhere to go. Those land on the object as `unmappedAttributes` and are named by the step that
applies it — here on `apim-contoso-556fa8`, whose token limit also set a header name and an
estimation flag:

```
  verified         item:policy/ea1ffb3ae788
                   gpt-5-mini: already present with the desired state; the source also set estimate-prompt-tokens=false, remaining-tokens-header-name=x-remaining-tokens, which the target has no equivalent for
```

— because `verified` otherwise reads as the whole policy having moved. A rate limit whose hourly
quota stayed behind is a different policy from the one APIM was enforcing, and the operator is the
one who has to decide whether that matters.

**Telemetry has exactly one path between the two products, and it is gated.** APIM reports to
Azure Application Insights; AI Gateway exports through OpenTelemetry. The only surface both
support is the **OTLP endpoint on an Application Insights resource**, which is off until an
administrator enables it. The `ApplicationInsights` exporter kind is accepted by the command and
carries nothing across from APIM, which is why it is never the proposal. Neither inventory states
any of this: an APIM logger records no destination the gateway could consume, so without it on the
plan the mapping reads as impossible rather than merely gated.

**Which resource is a question, not a prerequisite.** `item:telemetry/destination` asks it of any
source that reports telemetry — a logger, an `emit-token-metric` policy, or both — because the two
answers differ in what they disturb rather than in what they cost. Reusing the resource APIM
reports to — where there is one — keeps both products' telemetry in one place and changes a
resource other workloads may be reading; a new one leaves everything shared alone and every
existing dashboard and alert pointing where the gateway does not report. `gateway-metrics-only` and
`retain-in-apim` are the rest. The answer decides what `prereq:appinsights-otlp` then asks the
administrator to do — enable the endpoint, or create a resource with it enabled — and the exporter
is built from the OTLP endpoint the settled decision carries.

**Reuse is offered only when there is something to reuse.** `reuse-appinsights` appears when a
logger names an Application Insights resource — a `microsoft.insights/components` id, or an
`applicationInsights` logger identifying it by an instrumentation key this tool will not read.
Where nothing does, the option is absent rather than merely unproposed and the proposal is
`gateway-metrics-only`: an `azureMonitor` logger with no `resourceId` reports through the service's
diagnostic settings, which is not a resource an OTLP endpoint can be enabled on. The item carries
what was found — the loggers with their type and resource id, and the component ids that resolved —
so the answer to "is there one?" is in the plan rather than two `az` reads away. It is a fact of
the source, so a re-plan after the resource appears or goes makes the settled decision `stale`.

The `emit-token-metric` policy item is about its **dimensions**, which do not carry over one for
one, and nothing else: it stopped doubling as the destination's carrier, because an instance with
a logger and no such policy had nothing to settle at all, and two carriers for one fact is how
they drift apart.

**Use Microsoft Entra ID for runtime callers.** The default migration creates no API keys.
Accept `entra-rbac`, grant each caller the runtime roles it needs on specific models, aliases, or
MCP servers, and switch the caller to Entra tokens. Key-based access is a gateway-wide setting,
not a type of API key. Under the Phase 2 runtime access contract, new gateways default to
`properties.disableLocalAuth: true` (key-based access off); pre-Phase 2 gateways initialize to
`false` (on). Entra remains the migration default for both. The current API definition and pinned
CLI do not expose this property; these are the Phase 2 contract defaults, not a state this tool
has read or a claim that the rollout has completed. Migration does not change an existing
gateway's key-based access setting.

Supply each caller's Entra object ID (not application/client ID), principal type, and the full
resource IDs of its required assets. `prereq:caller-rbac` gives the role commands; apply does not
discover identities or create caller role assignments. Shared source credentials cannot identify
their consumers, so the operator supplies that mapping. Use `User`, `Group`, or `ServicePrincipal`
as the principal type, including `ServicePrincipal` for managed identities. Grant only the required
assets, not gateway-wide access:

```bash
# Accept the entra-rbac proposal on the access decision, then regenerate the plan.
migrate-apim summary plan.json --item access/subscriptions
migrate-apim plan --inventory inventory.json -o plan.json
migrate-apim apply --plan plan.json --inventory inventory.json --preflight

# Repeat this rehearsal/execute pair for every configuration phase, in order.
migrate-apim apply --plan plan.json --inventory inventory.json --next-phase
migrate-apim apply --plan plan.json --inventory inventory.json --next-phase --execute

# After the target assets exist, repeat only the applicable grants for each caller.
az role assignment create --role 'AI Gateway Models User' \
  --assignee-object-id <caller-object-id> --assignee-principal-type <principal-type> \
  --scope <model-or-alias-resource-id>
az role assignment create --role 'AI Gateway Tools User' \
  --assignee-object-id <caller-object-id> --assignee-principal-type <principal-type> \
  --scope <tool-server-resource-id>

# Record this only after changing the callers to Entra tokens and verifying runtime access.
migrate-apim apply --plan plan.json --inventory inventory.json \
  --acknowledge prereq:caller-rbac
```

An alias scope is `<gateway-resource-id>/workspaces/default/aliases/<alias-name>`; an MCP scope is
`<gateway-resource-id>/workspaces/default/toolServers/<server-name>`. Check both an allowed call
and a call outside the assigned scope using the caller's own identity. See
[caller authentication](https://ai.gateway.azure.com/docs/security/authenticate-entra) for tokens
and supported identities. If caller identities are not yet known, keep those callers on APIM.
Do not enable key-based access or skip a phase as a workaround for missing caller identities.

**Configuration completion is not caller cutover.** Run each configuration phase normally,
including `keys`, which creates no keys on the default path. No phase needs a skip or journal override.
Configuration completion does not acknowledge `prereq:caller-rbac`. The closing report lists it until
the operator records it; acknowledgement is an operator claim, not a runtime test by this tool.

**Explicit opt-in: keys for non-Entra clients.** Entra RBAC is the default, and APIM's built-in
`master` subscription is never migrated. For clients that cannot use Entra, choose
`gateway-key-per-consumer` and regenerate the plan. Before executing `keys`, acknowledge
`prereq:key-based-access` only after a gateway Owner confirms that key-based access is enabled.
This tool cannot check that setting automatically. Distribute the new credentials separately:
each migrated named key has one secret, sent with `Authorization: Bearer <key>` or
`api-key: <key>`, not `x-api-key`.

```bash
migrate-apim apply --plan plan.json --inventory inventory.json \
  --acknowledge prereq:key-based-access
```

**`--preflight` also asks for a list to be kept**, once, under the phases it just printed: one entry
per phase, ticked from what a run prints. A migration runs one phase per invocation over as many
turns, so the thing holding it together is a list outside the tool — and an agent told to keep one
in a skill file it read ten steps earlier does not reliably make it. Asked for where the phases are
printed, at the only command that always precedes the writes, it does.

`complete` matches what `--next-phase` will do rather than what was verified, so a phase it refuses
to hand back is never listed as pending; the written-but-unconfirmed part is marked instead of
hidden. A phase holding only work this tool has no builder for is listed as `by hand`: it has no
steps, so `--next-phase` passes over it, and off the list it would be the part of the plan nobody
ever runs. The phase being run is the other exception — it is listed whatever it holds, because
`no steps` is that phase's outcome and leaving it out would read as a phase still to come.

**The last phase ends by sending someone to the portal.** When no phases remain, `apply` — and
`--status` on a finished run — prints the gateway's deep link,
`https://ai.gateway.azure.com<resourceId>/overview`, under a reminder that everything above it is a
management read-back. The ARM id already begins with a slash, so it is appended to the host as it
stands; anything that is not an ARM id yields no link rather than a guessed one. Nothing prints
while phases remain, because mid-run a "go and check the gateway" line reads as a finished
migration.

**"No phases remain" is not "everything in the plan happened".** A phase whose content has no
builder here has no steps, so `--next-phase` passes over it and the run ends with that work applied
by nobody. The closing lines say so above the link — `4 item(s) in this plan have no builder here
and were not applied: policies (3), keys (1)` — because a closing paragraph that mentions only what
was provisioned is how a quarter of a plan goes missing.

**A prerequisite is checked, not taken on trust.** `prereq:foundry-rbac` names a grant outside this
resource provider, acknowledged by hand — and a migration ran to the end with the gateway identity
holding no access to any Foundry account, every management read passing, nothing to distinguish it
from a finished job. The grant is readable, so preflight reads it: once the gateway exists, each
scope is checked against the role the prerequisite asks for, and `foundryRoleMissing` names the
accounts without it. A read that fails is not a missing grant and is not reported as one.

The two can disagree — a role granted on the wrong principal, or on an account this plan does not
name — and the note says so rather than choosing: that line is marked `CONTRADICTED` and carries
both halves, because an acknowledgement is a claim about work somebody did and a read is evidence
about the state it left, and collapsing them to one word hides whichever half the reader needed.

**The closing lines name what is still outstanding**, not only what ran: items settled without the
fact needed to apply them (nothing was created for them), prerequisites never acknowledged (the
gateway reads as configured and does not serve traffic), and work no builder here can do. A run
that ends on "no phases remain" and leaves all three unsaid reads as a migration that finished.

Three properties make a partial run recoverable without a transaction:

| Property | Why |
| --- | --- |
| **Read before write** | A step reads its target first and skips the write when the desired state is already there — which is both how a re-run resumes and how an ambiguous failure recovers. An object that is there and *different* is named rather than overwritten |
| **The journal is the history** | `journal.json` records every attempt beside the plan, so the plan stays intent and a failed run resumes rather than restarts |
| **Ambiguity is named** | A write accepted but not readable back is `mutationUnknown`, never blindly retried — the next run reconciles it by reading the target |

`mutationUnknown` and `unverified` are different things and were once conflated. The first means the
write was accepted but its result could not be established; the second means the write succeeded and
this tool has no way to read it back at all. Only the first is an ambiguity to reconcile. The second
counts as done — requiring verification the tool is incapable of performing left a run stuck on a
step that had in fact succeeded — and is reported separately as "written but not confirmed by this
tool". Every capability that can be written now has a read-back, enforced by a test, so the second
case should not arise.

**An object already there is reconciled, not created a second time.** A read that found the object
and *disagreed* with it used to fall through to the identical create, which is how a `providers`
phase whose objects all existed in the gateway — serving inference and `tools/list` — reported "8 in
the plan, 3 failed, 5 verified". What a step does about a divergence depends on the command it
would run. `model-alias set`, `model policy set`, the `policy set-*` family and `identity assign`
each state the whole object and converge by being run again, so for those the write *is* the
reconcile and nothing changes. A create is not that: the catalogue says of `model-provider create`
that *"create is not guaranteed create-only"*, so sending it again either replaces what somebody
repaired by hand or is rejected for the name — and the rejection names the command rather than the
object that is already there. So a create whose object is present and different reports `conflict`:
nothing is written, the diverging fields are named, and the phase stops for a person to settle it.

Read-before-write cannot cover that alone, because a control-plane read that could not be performed
and one that found nothing both come back as a non-zero exit. So when the read established nothing
*and* the write was then refused, the step reads once more before concluding — and a target that
holds the desired state is reported as holding it, with the refusal quoted beside it. The three
answers a step gives about an object that is there are: already present with the desired state
(`verified`), present and not what the plan asks for (`conflict`, with the fields), and present with
nothing in it a read can compare against the plan (`unverified`, and not created again).

The settled decision is not among the fields compared. `steps_for` writes it onto every object of an
item that carries one so a builder can reach it — which identity to assign, which counter to
partition by — and no read returns it. Holding an object to it reported a tool server that was
exactly as planned as diverging: harmless while the answer to a divergence was "write it again", and
a stopped phase now that the answer is "do not overwrite what is there".

An item can produce several objects — an API with two models publishes two aliases — and every one
is executed; running only the first would quietly under-provision. A model's ARM id does not exist
until the models phase has created it, so aliases bind it at run time rather than guessing it at
planning time. `model-alias set` is used because it is the one documented create-or-update.

**Every provider and every model is titled.** The resource provider rejects `model-provider create`
and `model create` without a `--display-name` — *"(ValidationError) The displayName property is
required"* — so neither phase could complete against a shipped CLI at all, for any source, until
both builders emitted it. The title has to come from the planner, because only it knows what APIM
called the thing: a provider takes the backend's `title`, else the backend's `name`, else the
registration name, which is last because it is a slug — a `claude-backend` in the `finance`
workspace registers as `finance-claude-backend`, and titling it that shows a name APIM does not use
anywhere. A model takes the deployment name as the source spells it, before slugging, because the
slug keeps only what follows a colon and would title `gpt-4o:2024-08-06` as `2024-08-06`. Both
builders refuse an untitled object before they write the settings file rather than dropping the flag
and letting the service reject it, and the refusal quotes the service so the cause is not something
the reader has to reconstruct.

Secrets reach `az` only as `@file` with mode `0600`, never as scalar flags, because scalar flags
expose values in process arguments. The recorded `argv` redacts those paths. A step reads its target
*before* building the command, so a step already in the desired state — the commonest case on a
re-run — resolves no credential at all.

**The two sides are brought to one spelling before they are compared.** The service does not store
what the plan sends. `mcp create` takes `required: true` and a flat `mcp.url`, and the read comes
back `mode: "failClosed"` with the address at `mcp.endpoint.url`; a provider's `kind` is stored as
`modelProviderType`, its endpoint is wrapped in an object of its own, and its credential is lifted
out of the section it authenticates; a request rate limit's `count` and `period` are stored as
`callsPerPeriod` and `periodSeconds`. Diffed as written, an MCP server that `mcp create` had just
created, that `mcp show` returned as `Succeeded`, and that was answering `initialize` and
`tools/list` with its three tools came back as not matching the desired state, with nothing wrong
with it. Both sides are rewritten rather than the plan alone, because which spelling a read uses
depends on the installed extension — the catalogue pins b31, whose reads are flat, and b34 stores
the nested shape, so teaching the plan one release's names would fix that release and break the
other. Merging two spellings of one configuration is not the same as dropping a field from the
comparison: every rewrite is a renaming the extension's own write serializer performs, and the
values survive it untouched, so a read saying `failOpen` where `failClosed` was planned — or a
different URL, namespace, transport, account or rate — still fails. The rate-limit rename is gated
on the policy type, because a token limit's `count` is a token ceiling, and spelling that as a call
rate would compare a model's quota against a request rate and call them equal.

When a read does not satisfy the plan, the message **names up to three diverging fields with both
values**, because "the object exists but does not match the desired state" told the operator
nothing about which field to go and look at. An unmatched list element is diffed against the
nearest observed one: a member that read back with a single field wrong is a near miss, and "no
element matches" sends the reader after the wrong thing.

**A write-only field is skipped, not compared.** The control plane accepts `apiKey.value` on write
and omits it from every read, by design. Comparing the two can only ever fail, so an API-key
provider reported as mismatched however correctly it was configured. Verification now establishes
what can be read and says what it could not: a step whose object carries a credential is verified
with "its credential is write-only and was not read back". The same exclusion is why no credential
ever reaches a divergence message.

## One defect family, and the audit for it

Four bugs found while driving a real deployment were all the same mistake: **the tool asserting or
demanding something it cannot substantiate.** Providers configured against an identity nothing
created; a rehearsal recorded as work done; a write with no read-back, blocking forever on
verification the tool could not perform; a comparison against a field the API never returns.

That is the rule this project already enforces on the inventory — *a failed inference must not read
as a confident negative* — applied one level down and, at first, not applied at all. So the executor
was reviewed for the whole family. Five more:

| Occurrence | What it claimed | Why it was wrong |
| --- | --- | --- |
| List comparison checked length only | "verified" | An alias pointing at a **completely different model** verified cleanly. Verification in name only is worse than none, because it produces confidence |
| The name-collision check was gated on a runner the CLI never passed | "preflight clean" | A documented blocking check silently never ran |
| Four capabilities were mapped to phases with no command builder | a step that fails at execution | Work the tool cannot do, discovered after everything else was provisioned. Now reported by preflight as manual work |
| A recorded `verified` was trusted across a changed plan | "already verified" | The item kept its id but asked for something else; the old verification proved nothing about the new ask. Steps now carry a digest of what they were verified against |
| Nothing checked that a step's provider is one the plan creates | an executable plan | A model step naming a provider nothing registers fails mid-phase. Now a blocking preflight finding |

An audit is not a proof. Driving a whole migration on a live instance — `apim-contoso-556fa8`,
through all eight phases and on to an inference call, with each gap patched by hand as it appeared
— turned up four more of the same family. All four are fixed, and each is described where it
belongs above:

| Occurrence | What it claimed | Why it was wrong |
| --- | --- | --- |
| A read-back diffed the plan against the service's own spelling of the same object | "exists but does not match the desired state" | Said of an MCP server `mcp create` had just created, `mcp show` returned as `Succeeded`, and that was answering `tools/list`. [Both sides are now brought to one spelling](#applying-the-plan) before the comparison, and the message names the fields that diverge |
| A create whose read found the object and *disagreed* with it sent the create anyway | `failed`, about objects that were in the gateway serving traffic | "8 in the plan, 3 failed, 5 verified" while all eight existed and answered. A create that finds something different now reports [`conflict`](#applying-the-plan) and writes nothing |
| A Foundry provider took its `endpoint` from APIM's backend URL | "verified" | APIM's Azure OpenAI backend ends in `/openai`, so the gateway composed `…/openai/openai/v1/…` and 404'd every inference call. The provider read back verified either way, so nothing surfaced until a caller tried. [The account's own base URL](#model-resolution-per-provider) is the answer, and a `plannerGap` blocks the run when no account was read |
| The telemetry item offered `reuse-appinsights` | an option the operator could take | Nothing had established that such a resource existed, and on this source nothing did — the `azureMonitor` logger's null `resourceId` was in the inventory all along. [The option is now absent](#what-the-last-two-phases-apply) rather than merely unproposed |

The structural guards matter more than the individual fixes: completeness is derived rather than
stored, a phase's status is re-derived from the read on every run rather than kept, every capability
with a builder must have a reader (enforced by a test), write-only fields are skipped by
construction, and work the tool cannot perform is surfaced before the first write rather than
failing after the last.

What the same run found that is **not** this family, and is fixed too: `model-provider create` and
`model create` emitted no `--display-name`, which the service requires, so those two phases could
not complete against any source; a rehearsal printed a command that could not be pasted and hid its
`@file` payload, which is the one thing an operator is being asked to approve; and `--acknowledge`
recorded a prerequisite only on the paths that happened to write the journal afterwards.

What is still genuinely open is `telemetry.create`. It has never completed a write, so its read-back
shape is unobserved and nothing live has yet checked the comparison an exporter would go through —
which is the one condition under which every defect in both tables above stayed hidden. See
[Verified against](#verified-against).

The second open item is the `openApi` tool-server source. It is built now rather than placeheld —
a projected server plans as its source API's contract and no longer as a `kind: mcp` endpoint
pointing at that API's REST backend — but no part of the write has been driven live: none of the
four instances above was migrated with a tool server projected from a REST API. What has been
exercised is the ARM half, the export read and the link it returns; what has not is the fetch, the
inline `contentBase64` payload, the service accepting it, and what `mcp show` returns for such a
source.

The document can only be had at apply time. APIM's `ApiExport_Get` takes five formats at
`2025-09-01-preview` and every one of them is a `-link`: the definition is written to a storage blob
and the answer is a SAS URI valid for five minutes. So a `specSource` of `{"type": "url"}` is wrong
twice — it persists a credential in the plan file and points the gateway at an address that expires
before it reads it — and the inline shape is the only one left. The plan therefore carries
`$openApiFromExport`, holding the ARM read `collect` recorded, which `apply` resolves on its way to
the payload.

That resolution is the one request this tool makes outside the management plane, and it is bounded
as one: the ARM read is refused unless it is addressed to ARM, because the URL comes out of a file
an operator can edit and `ArmClient` would otherwise attach their management token to it; the link
is fetched with no credential of ours, over https only, following no redirect, under a size ceiling
and a timeout; it is never persisted and never quoted in an error, because a SAS URI *is* the
credential. The document is checked for the three things the target needs — JSON, an `openapi`
version, an absolute `servers[].url` — and repaired in none of them, since which host the tools
should be called at is a migration decision rather than a defect to patch over. A `$`-prefixed key
with no resolver is still refused before the payload is written, so a plan from the release that
carried `$fromExport` fails closed rather than half-resolving.

## Development

```bash
cd tools/migrate-apim
uv venv .venv && uv pip install --python .venv/bin/python pytest jsonschema
.venv/bin/python -m pytest -q
```

1041 tests cover secret classification and recipes, policy normalization, asset detection, rule
selection and the compiler, the planner's items and their adaptation, and every `apply` builder and
its read-back — plus a full collector run against a canned ARM surface (`tests/fake_arm.py`) that
mirrors the shapes that matter: a passthrough MCP server, a tool projection over REST, a Foundry
model API behind a weighted backend pool with a managed-identity credential, a model API detectable
only by naming convention, a Foundry-hosted A2A agent, a workspace holding a unified model API over a
`languageModel` backend, an Azure OpenAI import whose assistants and vector-store surface cannot
move, and a plain REST API that must be excluded.

The suite must stay offline. `tests/test_collect.py` builds options through a local `options()`
helper that pins `cognitive_api_version`, because leaving it unset makes `FoundryResolver` ask
`az provider show` for the newest version — which turns a unit test into a network call.

### Verified against

`collect` was developed and checked against four live instances:

| Instance | What it exercised |
| --- | --- |
| `apim-gateway-demo` (StandardV2) | Passthrough MCP, REST-projected MCP, an orphaned Foundry backend, policy fragments with C# expressions, scoped subscriptions |
| `apim-cowork-mcp-d308bf6a` (Developer) | An MCP API with no upstream configured at all |
| `a365-bugbash-v2` (StandardV2) | Foundry model API with managed-identity auth and 50 inference operations, a third-party model API behind wildcard operations, `llm-token-limit`, a hosted MCP backend, a Foundry-hosted A2A agent, and a workspace serving a unified model API over an Anthropic `languageModel` backend |
| `apim-contoso-556fa8` (BasicV2) | A Foundry model API on a managed identity carrying an `llm-token-limit` and a `set-header`, a passthrough MCP server, and an `azureMonitor` logger naming no resource at all. The one driven the whole way through `apply` to an inference call, and the source the second round of defects above was found on |

The emitted OpenAPI export recipe was executed to confirm it returns a usable document link. The AI
Gateway target shapes were read from live `Microsoft.ApiManagement/aigateways` resources at API
version `2026-09-01-preview`.

The `policies` and `keys` builders — `model.policy`, `policy.update`, `key.create`,
`telemetry.create` — were planned and rehearsed end to end against `a365-bugbash-v2` and the
gateway migrated from it, which produced three `model policy set` commands carrying each API's own
ceiling. Every argv they build was checked against the installed extension's own parser — which is
a weaker guarantee than it sounds, and the missing `--display-name` is what showed it: the parser
accepts a command the resource provider then rejects, so only a write can settle that a command is
complete.

**`model.policy` is verified end to end.** Three token limits were written to the gateway migrated
from `a365-bugbash-v2` and read back: 10000/minute on the two models of the API that set it, 1000
on the model of the API that set that, each partitioned by `identity`. Re-running the phase
rewrites nothing and reports them already present, so the reconcile path is exercised too.

Two things only the live write could find. The first run wrote the policy correctly and reported
*"the object exists but does not match the desired state"*, because a token limit reads back from
`model show` in a different shape from the one the command takes — `count` a number where the plan
holds the source attribute's string, `counterKey` always an array, and a `scope` the service adds.
The same defect family as `_model_desired` and `_alias_desired` before it, and now pinned to that
live response. It kept recurring — on a provider, on an MCP server, on a request rate limit — until
the fix stopped being a per-capability shaper and became the rewriting of [both sides to one
spelling](#applying-the-plan). The second is below: what the source set and the target has no field
for.

**`policy.update` and `key.create` are verified end to end**, by adding a `rate-limit-by-key`, an
`ip-filter` and an `llm-emit-token-metric` to a live APIM API, re-collecting, re-planning and
applying them to the gateway. Both source-side and gateway-side state were restored afterwards.
That round trip found two more defects a rehearsal could not:

- APIM writes `action="forbid"`; the CLI takes `Allow` or `Deny`. Capitalising the source word
  produced `Forbid`, which is rejected — on the commoner of the two actions, since a block list is
  likelier than an allow list.
- APIM writes arbitrary `from`–`to` address ranges and the gateway takes **CIDR only**, which it
  says by refusing the write: *"ipFilter.cidrRanges entries must be valid CIDR ranges"*. An
  arbitrary range is not one CIDR block but a set of them, so each is expanded into the exact
  cover — `192.0.2.1-192.0.2.254` is fourteen blocks, and no address more or fewer than the source
  let through. Anything that will not convert is named on the object rather than dropped, because a
  filter with a hole still reads as a filter.

Their read-backs are pinned to live responses too: the baseline comes back as an array of
`{"callsPerPeriod": 100000, "counterKey": ["identity"], "periodSeconds": 60, "scope": "workspace"}`
and `{"action": "deny", "cidrRanges": [...], "scope": "resource"}` — numbers where the plan holds
the source's strings, the action lowercased, and the ranges under a name the command never uses.
Until the filter had been written, that check could only compare the type, which passed any filter
at all however wrong its addresses.

**`telemetry.create` has not completed a write.** Its payload is verified as far as the service's
own validator, which rejected two invented shapes and named the real fields: an OpenTelemetry
exporter needs at least one of `metricsEndpoint`, `logsEndpoint` or `tracesEndpoint`, and an
Application Insights one a `connectionString`. Both are now checked before the command runs, and
the `needsFact` guidance names them. Past validation, `telemetry-exporter create` returns
`InternalServerError` on the gateway it was tried against — for both kinds, invoked directly from
the CLI with payloads the validator accepted, so it is the service rather than this tool. The
builder is therefore unconfirmed beyond its argv, and its read-back shape is still unobserved.

Not otherwise exercised against live configuration, and therefore the next things to re-check:
self-hosted gateways, backend pools in production shapes, workspace-scoped products and
subscriptions, an A2A agent hosted outside Foundry, `apiFormat` values other than
`anthropic-messages`, and non-Azure providers whose model catalogue needs `resolve-models`.
