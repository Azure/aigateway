# Migration Tool Architecture

The tool maps APIM assets to Azure AI Gateway capabilities. It does this through two data files that describe the target platform, paired with a planner that reads them.

## Two-File Contract

### `capabilities/aigateway-<version>.json`

Declares what the `az aigateway` CLI extension can do. Paired to one CLI release, named in its own `cliEvidence.documentedVersion` and in its filename. Contains:

- **`capabilities[]`** — Target-side operations available to the tool, with their options, required fields, and known limitations.
- **`unsupported[]`** — Behaviors the target cannot provide.
- **`serviceOnly[]`** — Behaviors the target can provide but the CLI cannot author. Separate from `unsupported` because one means "cannot migrate", the other means "migrate by hand".
- **`cliEvidence`** — The CLI revision this catalog was written against. Used to verify the installed extension matches.
- **`sourceProfiles`** — Which APIM SKUs are supported as migration sources.

### `capabilities/rules.json`

Declares how APIM shapes map to target capabilities. Never versioned separately; versioned with the catalog it references. Contains:

**What belongs in this file, and what does not.** `rules.json` is the AI Gateway
mapping, versioned with the capability catalog it names in `targetCapabilities`.
The test for a rule is whether it moves when the target moves: "AI Gateway
exposes no A2A building block" and "no caching on the typed gateway" are claims
about a release, and a release that changed them would change the rule. A
decision that holds whatever AI Gateway ever ships is not a mapping, however
much it looks like one — it has no `capabilityId`, makes no claim about the
target, and belongs in the planner.

The coverage gate is the case that proved it. "A failed control-plane read is
unknown rather than absent, and unknown coverage cannot be accepted as a loss"
is a fact about the collection run and about what may be concluded from
silence. It sat in this file as the only rule answering to nothing in the
catalog, and — not coincidentally — the only one whose `selects` named no APIM
object. The path never fit because the rule was never a mapping.

Every rule names the object it judges in `selects`, by where that object lives: a path into the inventory, with `[]` for "each of these". It narrows with `where` (field predicates on that object) or `fallback` (the rule that answers when nothing above it did), and then declares the decision. The paths are APIM's object graph, because that is what a rule is about: an API, a policy element, a product, a workspace. One API raises several questions and they are decided separately, so they are several paths: `apim.apis[].operations[]` is not `assets.models[].models`. Take the path, open the inventory, see the object — and `compile` checks both halves against `inventory.schema.json`, which a label like `publishedSurface` could not be checked against at all.

A path under `apim.` carries a further claim: that these are APIM's objects. So it has to be APIM's the whole way down, and `apim-path-is-apim` asks `_api_source` — the one place an APIM API's fields are written down — rather than the schema, which is a file we write and can widen until it certifies anything. A *reading* of an APIM object may be a `where` key (`apim.apis[]` narrowed on `pattern`, which reads honestly: APIM's object, our reading, and you can tell which is which) but never a path segment. `apim.apis[].endpoints.surface` shipped once: `endpoints` is a decomposition of ours and `surface` is a judgment about the target, and declaring both on `apim.apis[]` made the checker certify them.

- **`assets[]`** — The questions asked about one API: `apim.apis[]`, `apim.apis[].operations[]` and `apim.backends[].pool.sessionAffinity` are APIM's objects; `assets.models[].endpoints.translation`, `assets.models[].models`, `assets.models[].models.resolved[]`, `assets.mcpServers[].toolDiscovery` and `assets.modelProviders[]` are this tool's readings, and their paths say so. Which APIs a rule means it says in `where`: `type` is APIM's own discriminator (`mcp`, `a2a`), `pattern` and `role` are this tool's reading of that API — `role` because an http-typed API can still be a model API and APIM has no field that says so. One rule here does not name an APIM path and says why in a `note`: `assets.modelProviders[]`, because a model provider is an upstream endpoint APIM reaches through a backend *or* an API's serviceUrl, and no single APIM object is all of them. Each declares:
  - `verdict` — `native` (direct map), `partial` (decision needed), `gap` (no target), `handled` (carried elsewhere), `notApplicable` (skip it)
  - `capabilityId` — Which capability in the catalog handles this
  - `answer` — How the question is answered: `choose` one of `options`, or `supply` the data the decision carries (a model list, a name per member). It was `itemKind`, seven labels of which six meant "pick one of options" and differed only in what they were called; the distinction an agent or a UI has to act on is picker or form, and that is the one kept
  - `options` — If `partial`, the choices the operator can make
  - `proposal` — If `partial`, the recommended choice

- **`structural[]`** — The questions asked about the service rather than one API: `apim.workspaces[]`, `apim.subscriptions`, `apim.loggers`, `apim.certificates`, `apim.authorizationProviders`, `apim.policies[]`, plus `service.identity` and `service.networking.targetRequirement`. `collection.coverage[]` is the one path here that is not APIM's, and says why in a `note`: it records what this run managed to read, and a failed read is unknown rather than absent. A rule may narrow with `where` where one object resolves to several cases: a policy fragment — `policies[]`, filtered on `scope.level` by `plan._policy_fragments` — pins a `disposition`, because a fragment the target must dissolve is not a fragment nothing includes, and neither is an `include-fragment` naming one the inventory does not hold. Telemetry narrows the same way: `apim.loggers` pins `reportsToAppInsights`, because the options an operator may take are not the same when there is an Application Insights resource to reuse and when there is not — and `reuse-appinsights` was proposed to an instance whose only logger was `azureMonitor` with a null `resourceId`, which reports through diagnostic settings and names no resource at all. No field answers it: `loggerType` alone cannot, and `resourceId` alone cannot either, since it is optional on every type and carries a namespace on an Event Hub logger. `disposition` and `reportsToAppInsights` are the two predicates no record carries; each site declares its own `computed` so the path check knows there is nothing to check it against.

  A `where` predicate takes one of three forms and no others: `key: value` is equals, `key: [a, b]` is one of, and `key: {"nonEmpty": bool}` is non-empty or empty — named for what it tests, since truthiness is not a null check and `inferenceRoutes: []`, a model declaring it serves no route, is empty rather than absent. They were two blocks until `derived` was checked against what each of its five keys actually computed — `policiesBypassed: true` tested `policiesApplied is False`, an equality on a real field, misfiled and inverted in the name so a reader had to negate it; the other four were a non-empty test on a field the collector writes. Folding them in is only an improvement while `where` stays small, so `compile` closes the set: a predicate needing `contains`, `gt` or `matches` belongs in code, where it can say why.

- **`policies[]`** — How APIM policies map to AI Gateway policies. Every rule here `selects: apim.policies[].elements[]`. Ordinary rules narrow by element name (`where.name`) or by family (`where.family`), and every one of them that holds applies: there is no order and no first match, and a rule that pins nothing about a field is not narrowed by it. Two rules named `fallback: true` answer only for an element no ordinary rule matched — one for anything carrying a policy expression (`where.expressionIds: {"nonEmpty": true}`), and one terminal rule pinning no predicate at all, which answers for everything else. That ordering used to live in the code, where nothing in the data showed it.

  The terminal rule is what makes an unmapped element impossible rather than unlikely: before it, an element matching no rule was dropped where it was classified, and the ones that vanished were those carrying *no* expression, since an expression at least reached the rule above. It is a net and not a mapping, so `compile` holds every element in `policy.FAMILIES` to a rule of its own or a family rule and fails if one is left to it. The planner counts what reaches it alone into `policyCoverage.unrecognised` on the plan.

- **`publishableRoutes[]`** — The four routes AI Gateway publishes (`/openai/v1/chat/completions`, `/v1/messages`, etc.). Used twice: to decide what part of a model API surface can move, and — through the `publishable` reading on a resolved model — whether an individual model can move at all.

  A model declares its own routes: a Foundry deployment's `capabilities` map, or a backend's stated dialect. A deployment whose capabilities name none of the four cannot be reached through the gateway, so registering it produces a model that reads as migrated and fails at the upstream on the first call. `publishable: false` is that claim and raises a decision; `publishable: null` is the absence of one, for a backend whose dialect could not be read, and keeps the native default because the dialect rules ask about that instead.

  The values in that map are the strings `"true"` and `"false"`, so the value has to be compared and not tested — reading only the key published a deployment that said `chatCompletion: "false"`, and `bool("false")` is `True`.

## How the Planner Uses Both

```
┌─────────────────────┐
│ capabilities.json   │ (CLI commands that exist)
│   + rules.json      │ (How APIM shapes map to those commands)
└──────────┬──────────┘
           │
           ▼
┌─────────────────────┐
│  CapabilityMap      │ (loads both files)
│ .capabilities{}     │ (lookup by id)
│ .asset_rules()      │ (get all asset rules)
│ .policy_rules()     │ (every rule that applies)
└──────────┬──────────┘
           │
           ▼
┌─────────────────────┐
│  PlanBuilder        │
│  (reads inventory)  │
└──────────┬──────────┘
           │
     ┌─────┴──────────────────────────────┐
     │                                    │
     ▼                                    ▼
┌─────────────────┐          ┌──────────────────────┐
│ For each asset: │          │ For each policy:     │
│ .asset_rules()  │          │ .policy_rules()      │
│    ↓            │          │    ↓                 │
│ selects: where  │          │ selects: apim.policies[] │
│ the object is   │          │          .elements[] │
│    ↓            │          │    ↓                 │
│ where: which    │          │ where: name, family  │
│ rules apply     │          │    ↓                 │
│    ↓            │          │ Combine every rule   │
│ Combine them    │          │ that applied         │
│    ↓            │          │    ↓                 │
│ Get capability  │          │ Get capability id    │
│ from catalog    │          │    ↓                 │
│    ↓            │          │ Build plan item      │
│ Build plan item │          │                      │
│ with verdict    │          │                      │
└─────────────────┘          └──────────────────────┘
     │                                    │
     └─────────────────┬──────────────────┘
                       │
                       ▼
             ┌──────────────────┐
             │  plan.json       │
             │ (items ready or  │
             │  needing choice) │
             └──────────────────┘
```

### `capabilities/cli-surface-<version>.json`

What one released wheel actually offers: every `az aigateway` command and the options it exposes, exported by `scripts/azcli_aigw_export.py` from an installed extension. It carries the wheel's SHA-256, which is the same digest `cliEvidence.wheelSha256` names — that pairing is what stops a snapshot being checked against a release it did not come from.

The exporter requires the command-tree and argument sections it understands. If the CLI changes their structure, it fails with the affected command and unparsed line rather than silently writing an incomplete snapshot.

The catalog says what the tool intends to call; the snapshot says what exists. `compile` compares them.

## Agent-proposed routing translations

CEL is an expression language, not a portable APIM policy. This translation targets alias
backend `when` because it answers the same routing question as a conditional
`set-backend-service`: which upstream can handle this request? Other uses of CEL need their
own target fields and validation rules. The planner does not translate arbitrary APIM expressions.

The policy graph identifies conditional backend selection. The planner groups those sites per
model API so the operator decides on one complete alias routing proposal, not independent
branches that may overlap. It records the ordered enclosing branches, expression records,
include sites and planned alias backends as source evidence. The evidence participates in the
decision's member digest; a stale answer is not used to build alias objects.

The planner validates the approved proposal offline and attaches conditions to the existing alias
objects only after decision merge. This keeps one writer per alias. Preflight rejects invalid or
unmaterialized proposals. Apply relies on the pinned CLI contract and normalizes stored and
desired conditions before comparing them, treating missing and null as
unconditional and preserving CEL case. None of these checks proves parity with APIM's routing.

## Subscription keys and caller identity

Microsoft Entra ID is the default authentication for runtime callers. The planner
proposes `entra-rbac` first, explains that it creates no API keys, and produces no
key targets when the operator accepts it. This path works with gateway-wide
key-based access disabled.

The Phase 2 runtime access contract defines `properties.disableLocalAuth`: `true`
(off) for new gateways and initialized to `false` (on) for pre-Phase 2 gateways.
Only a gateway Owner can change the setting, with risk acknowledgment when enabling,
subject to Azure Policy. These are contract semantics, not an assertion that the
current API/CLI exposes the setting or that rollout is complete.
Migration does not toggle the target's key-based access setting.

`prereq:caller-rbac` is the manual identity cutover boundary. An operator must supply
each caller's Entra object ID, principal type, and least-privilege model/alias or
tool-server scopes, then assign runtime roles and verify the callers using tokens.
APIM's shared credentials cannot identify their consumers. No catalog capability
is claimed for automatic identity discovery or caller role-assignment apply.

Configuration phases and caller cutover remain separate. Run every phase in order,
including keys (no key creation on the default path), without a skip or journal
override. Configuration completion does not acknowledge the caller prerequisite or
prove runtime access. Callers without an identity mapping remain on APIM until that
work is done.

`gateway-key-per-consumer` is an explicit opt-in for non-Entra clients only. It
creates fresh gateway-wide keys for ordinary subscriptions, never APIM's built-in
master subscription. The planner recognizes master by source resource name or
subscription ID, not display name or service-wide scope. Preflight and the key
command builder reject master targets in older plans as well.

Plans producing key targets add `prereq:key-based-access`. Execution of the entire
keys phase stops before any step until the operator acknowledges that a gateway
Owner confirmed access is enabled. Rehearsal stays read-only and available; earlier
configuration phases can create the gateway before that confirmation. Returning to
`entra-rbac` removes the key prerequisite. The current AIGateway API definition and
pinned CLI do not expose `disableLocalAuth`, so this is a manual confirmation gate,
not a live state check or automatic toggle. Unsupported state detection remains
explicitly unknown after acknowledgment. If state cannot be established or access
is disabled, stop the opt-in and re-plan for Entra.

Key metadata read-back does not establish access: Phase 2 allows metadata GET and
DELETE while disabled, but blocks authorized mutations and `listSecrets` with
`409 LocalAuthDisabled`, and rejects runtime keys with `401`. Migrated key clients
use `Authorization: Bearer` or `api-key`, never `x-api-key`, and each named key has
one secret with no secondary key. Backend provider credentials are a separate
contract.

## The Version Contract

When adopting a new Azure CLI extension release:

1. **Update the CLI** — `az aigateway` gains the command and options.
2. **Re-export the surface** — `scripts/azcli_aigw_export.py --wheel <wheel> --out capabilities/cli-surface-<version>.json`, against the extension installed into its own `AZURE_EXTENSION_DIR`.
3. **Update `capabilities/aigateway-<version>.json`** — Update `cliEvidence` and record the release delta. Add a capability only for a supported source mapping with a builder and reader, or an explicit hand-applied mapping. Classify any lost capability as `unsupported` or `serviceOnly` based on service evidence, not on CLI silence.
4. **Update `capabilities/rules.json`** — Change the rules for any new or changed source mappings, and point `targetCapabilities` at the catalog.
5. **Rename the catalog to match the release** — `DEFAULT_CATALOG` globs `capabilities/aigateway-*.json` and requires exactly one match. Do not leave a second catalog; entry points without `--capabilities` cannot resolve a default in that case.
6. **Compile** — `migrate-apim compile` must pass. It is the step that makes the rest of this list checkable rather than advisory.
7. **Verify changed writes and reads** — Update the builder and reader when the CLI changes a command or returned shape, and verify the read-back on a live gateway.

## Compilation

A data-driven contract is only as good as the checking of it. Two claims used to go unverified, and both were wrong in shipped releases: the catalog declared `az aigateway mcp import`, which exists in no release, and `model-provider import --foundry`, where the flag is `--foundry-resource-id`; `rules.json` carried thirteen rules no selection site could ever choose, five of them matching on keys no collector emits. Neither could fail a test — the suite injects a probe, so a fabricated command answers whatever the fake says, and a rule nobody selects is a rule nobody notices.

`migrate-apim compile` settles both, offline:

| Claim | How it is checked |
|---|---|
| The commands exist | Each capability's `command` and `read` path is in the surface snapshot |
| The options exist | Each declared and each required option is in that command's options |
| Nothing the CLI insists on is missing | Every option the snapshot marks `[Required]`, other than the identity arguments `apply` supplies from the plan's target, is one the catalog marks required |
| The snapshot is of this release | Its `wheelSha256` and version equal the catalog's `cliEvidence` |
| Each `serviceOnly` entry is evidenced | It names its `cliGap`, `evidence` and `authoring`, is not also `unsupported`, and one recording no `property` with `values` or a `shape` says what is missing in `incomplete` |
| One release, named consistently | Catalog filename and `targetCapabilities` agree with the `cliEvidence` version |
| A newer release exists | With `--newest-release`, whether anything newer than the documented version is published — a suggestion, see below |
| The shapes are well formed | Both files against `schemas/capabilities.schema.json` and `schemas/rules.schema.json`, `additionalProperties` closed |
| Every rule can be selected | Each rule is governed by a registered selector (below) |
| Every path is a real one | What a site selects, and every field it narrows on, is declared in `inventory.schema.json` |
| Every rule field has a reader | Each field is one that some site able to select the rule declares it `reads` |
| Several rules about one subject add up | Two rules a site could apply to one subject name no different `capabilityId` or `target` — a subject has one of each, and combining would take one and never build the other — and the proposal their combination makes is one of the options it offers. Two rules looking alike to the site that selects them used to be the error; under first-match the second was dead data, and now it is ordinary |
| `where` stays three forms wide | Every predicate is equals, one of, or `{"nonEmpty": bool}` |
| Every `partialWhen` condition does something | Each condition a rule demotes on is one `plan._PARTIAL_WHEN` pairs with a predicate, and that set and the one `$defs.partialWhen` allows are equal in both directions. The schema said what was legal and the planner said what did anything, with nothing between them: a condition added to both the schema and a rule, with the predicate forgotten, validated and never fired, so the element kept the stronger verdict the rule existed to take away — and no test could catch it, because an inert rule has no behaviour to pin |

Three severities. **Errors** fail the command. **Warnings** — a field no site reads, a version that cannot be compared — are advisory, and `--strict` promotes them; `--strict` passes on the committed data, which is the only state in which it is worth having, since a mode that cannot pass is a mode nobody runs. **Suggestions** are never fatal, not even under `--strict`, and are counted apart from the tally so a clean compile still reads as clean.

A newer release existing is a suggestion. The catalog is a claim about one release, checked against that release, and another one shipping does not make it false — there is nothing wrong to report. Calling it a warning put a problem in CI that was not there, and under `--strict` would have failed this tool's build on somebody else's release. What it is, is the moment to consider adopting, said to whoever is already editing the table.

The catalog says which release to install; nothing here reads `cli/` to find out. `cli/install.sh` is the CLI's own artifact and moves when the CLI releases, so checking the catalog against it would have made the newest release the only one the catalog could ever pin — and then every run would validate against latest, which is the opposite of pinning. the export job in `migrate-apim.yml` takes the version and digest from `cliEvidence` and installs exactly that wheel. The installers keep their own pin honest through `cli/tests/test_installers.py`.

### The selector registry

One question is answered in one place for the same reason. `migrate_apim/policy.py` owns which policy governs which API: the scope chain, `<base />` inheritance, fragment splicing and the workspace qualification of every name. `collect` asks it to decide what authenticates a backend and `plan` asks it to decide what a policy item covers, so the two cannot drift — which they had, the collector folding in the product and global policy but never the workspace, and the planner answering for neither a fragment nor an operation. Nothing is re-derived to answer it: `include-fragment` and `base` are already elements in the inventory, each with its section and path.

`compile` holds two invariants that keep this true rather than aspirational: every path a site selects on has at least one rule, so a question the planner asks cannot be answered in code instead of in the file; and every path a site names — what it selects, and that path plus each `where` key — is one `inventory.schema.json` declares, so a rule cannot match on something no record carries and simply never fire. Both are checked against the registry the planner itself uses.

Reachability is checkable only because selection happens in one place. `migrate_apim/dispatch.py` defines `Selector`, which both performs a match and states what the match looks at; `plan.py` and `capability.py` declare one per selection site. `compile` imports those modules and reads `dispatch.REGISTRY`, so the contract it checks is the one the planner runs — not a second declaration that can drift from it.

A selector *governs* a rule when the rule selects the path that site selects, its `where` keys are a subset of the ones that site examines, and every literal it pins is one that site accepts. Subset, not equality: a rule may pin fewer keys, but pinning more means the surplus is silently ignored and the rule matches more broadly than it reads.

A selector also declares what it `reads`: the rule fields it consumes once it has chosen one. A field outside that union is a field somebody wrote expecting an effect it does not have — the same defect as an unreadable `where` key, one layer in — and it is found the same way, by asking the sites rather than by keeping a list in the checker. A list in the checker is a second declaration, and it drifted: `constraints` and `toolDiscoveryGuidance` sat unread for releases because nobody thought to add them to it.

This is why the six `plan._structural` branches declare six selectors rather than one, and why `apim.apis[].endpoints.translation` has two: branches that share a path and nothing else each raise a different item and take a different set of fields, and a single selector would have to declare the union — excusing a field on the workspace rule because the telemetry branch happens to read it, or a `proposal` on the indeterminate-dialect rule that nothing reads. The declaration is only worth having while it is the narrowest true one.

Adding a selection site means declaring a selector there. A rule that no selector governs is an error, with the reason given — an unread key is a different mistake from an unknown value, and they have different fixes.

## The Probe

When the planner runs with `--probe-cli`, it reconciles the declared catalog against the installed extension:

```python
CapabilityMap.probe()
  for each capability:
    if command not in installed CLI:
      support = "unavailable"
    elif required_options not in installed options:
      support = "unavailable"
    else:
      support = "conditional"
```

A capability `declared` in the catalog but `unavailable` in the installed CLI becomes a plan item with `capabilityUnavailable`, pointing the operator to upgrade the extension.

## What Stays Out

- **AI Gateway internals** — The tool describes what the CLI can do, not how the gateway implements it.
- **Source code assumptions about the target** — No hardcoded knowledge of "aliases are limited to 30 models" or "AI Gateway publishes four routes". Read it from the data files instead.
- **LLM instructions with platform details** — Agents derive capability facts from the codebase, schemas, and data files.

## Testing

The test suite provides a fake probe (`tests/test_collect.py`, `tests/test_capability.py`) so tests are offline. A new capability is tested by:

1. Adding it to `aigateway-<version>.json`.
2. Adding a rule to `rules.json`.
3. Adding a test case that verifies the planner produces the right item.
4. Running the plan and apply builders against the test case.

The rule proves the planner selects the work; the builder and reader must separately prove that `apply` can perform it.

The fake probe is also the reason `compile` exists. It answers whatever a test tells it to, so it can confirm that the planner handles an unavailable capability correctly, but it can say nothing about whether the capability is real. `tests/test_compile.py` covers the other half, by reconstructing each defect that shipped and asserting the compiler names it.

## CI

`.github/workflows/migrate-apim.yml` runs on every pull request and push touching the tool, with one job per link in the chain:

| Job | What it proves | Needs |
|---|---|---|
| `compile` | the catalog and rules compile against the committed snapshot, the suite passes, and a newer `cli-v*` release is reported | nothing — offline, no `az`, no credentials |
| `export` | the committed snapshot is what the pinned wheel really offers | the Azure CLI and the network |

Together they give catalog ⊆ reality, and neither covers the other: `compile` can gate every change only because it trusts the snapshot, and a snapshot is a file somebody could hand-edit.

They are one workflow because they were never independent. The snapshot cannot change without `capabilities/` changing, so `export` never had a reason to run that `compile` did not also have — two files meant two statuses to read for one answer.

Neither is wired to `cli-v*` tags. A CLI release is not this tool's build to redden, so the "a newer release exists" signal is raised offline, where the person it is addressed to is already standing. The cost is that it is only asked when somebody touches this tool: a pin can sit stale between visits, but it cannot be stale while being worked on.

The drift check compares what two snapshots *claim* — version, digest, commands, options — rather than their bytes. The file also records the azure-cli-core that produced it, and that runner installs whatever is current; a byte comparison would report the next core release as drift in the wheel, which is both wrong and the kind of wrong that teaches people to ignore the check. `azcli_aigw_export.py --compare` is that comparison, and it names the command and flag that moved, so the log says what to re-pin rather than only that something did.
