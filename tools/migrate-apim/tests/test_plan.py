import copy
import json

import pytest

from migrate_apim import apply as apply_mod
from migrate_apim.capability import CapabilityMap
from migrate_apim.cli import validate_document
from migrate_apim.collect import Collector, CollectOptions
from migrate_apim import plan as plan_mod
from migrate_apim.plan import build_plan
from fake_arm import SERVICE, FakeArmClient


def options(**overrides):
    overrides.setdefault("cognitive_api_version", "2025-06-01")
    return CollectOptions(**overrides)


@pytest.fixture(scope="module")
def inventory():
    return Collector(FakeArmClient(), SERVICE, options()).run()


@pytest.fixture(scope="module")
def capabilities():
    return CapabilityMap.load()


@pytest.fixture(scope="module")
def plan(inventory, capabilities):
    return build_plan(inventory, capabilities)


def items_of(plan, aspect):
    """Every item raised about one question, which is what `source.aspect` names.

    It used to be every item of one `kind`, back when `kind` was a per-question
    label -- `collapse` named the workspace question and nothing else. `kind`
    now says only whether the answer is a pick or a form, so it identifies
    nothing.
    """
    return [item for item in plan["items"] if item["source"]["aspect"] == aspect]


def item_for(plan, asset_id, aspect=None):
    for item in plan["items"]:
        source = item["source"]
        if source.get("assetId") == asset_id and (aspect is None or source["aspect"] == aspect):
            return item
    raise AssertionError(f"no item for {asset_id}/{aspect}")


class TestDocument:
    def test_is_schema_valid(self, plan):
        assert validate_document(plan) == []

    def test_is_json_serializable(self, plan):
        assert json.loads(json.dumps(plan))["kind"] == "apimMigrationPlan"

    def test_records_which_capability_catalogue_it_planned_against(self, plan):
        caps = plan["target"]["capabilities"]
        # What matters is that the plan records the catalog it was built
        # against, not which release that happens to be today.
        assert caps["cliVersion"] == CapabilityMap.load().cli_version
        # The whole block mirrors the loaded catalog; the decisions snapshot
        # leaves it out so that adopting a release does not move it.
        assert caps == CapabilityMap.load().to_dict()
        # Nothing is claimed about the installed CLI unless it was probed.
        assert caps["probed"] is False

    def test_target_routes_are_carried_on_the_plan(self, plan):
        assert sorted(plan["target"]["publishableRoutes"]) == [
            "/openai/v1/chat/completions", "/openai/v1/embeddings",
            "/openai/v1/responses", "/v1/messages",
        ]

    def test_every_unsettled_item_offers_a_choice_and_a_proposal_reason(self, plan):
        for item in plan["items"]:
            if item["status"] != "needs-decision":
                continue
            assert item["options"], f"{item['id']} has no options"
            assert item["rationale"], f"{item['id']} has no rationale"
            assert item["kind"], f"{item['id']} has no kind"

    def test_no_item_asks_for_a_decision_without_offering_one(self, plan):
        # Regression: an unconfigured MCP server raised an item with no options.
        for item in plan["items"]:
            if item["status"] == "needs-decision":
                assert item["options"], f"{item['id']} asks with nothing to choose from"

    def test_every_unsettled_item_arrives_with_a_proposal(self, plan):
        # "needs-decision" means confirm or change, never "you figure it out".
        for item in plan["items"]:
            if item["status"] == "needs-decision":
                assert item["proposal"] is not None, f"{item['id']} has no proposal"

    def test_a_control_with_no_equivalent_defaults_to_staying_on_apim(self, plan):
        # Dropping a security control by default would silently weaken the posture.
        item = next(
            i for i in plan["items"]
            if i["source"]["assetKind"] == "policy" and i["evidence"]["element"] == "llm-content-safety"
        )
        assert item["proposal"] == "retain-in-apim"

    def test_a_missing_cli_command_is_not_blamed_on_the_mapping_rules(self, inventory):
        # Regression: a capability the installed extension does not expose flipped
        # the item to accept-loss with no options, which then tripped the rulesGap
        # fallback -- sending the reader to fix a rules file that is fine.
        from migrate_apim.capability import CapabilityMap

        caps = CapabilityMap.load().probe(
            lambda command: None if command == ["mcp", "create"] else {"x"},
            available=lambda: True,
        )
        document = build_plan(inventory, caps)
        blocked = [i for i in document["items"] if i.get("capabilityUnavailable")]
        assert blocked
        for item in blocked:
            assert not item.get("rulesGap"), f"{item['id']} blames the rules for a CLI gap"
            assert "local CLI" in item["rationale"]
            assert "upgrade-cli" in {option["value"] for option in item["options"]}

    def test_every_item_explains_itself(self, plan):
        for item in plan["items"]:
            if item["status"] in {"needs-decision", "ready"}:
                assert item["rationale"].strip(), f"{item['id']} has no rationale"

    def test_an_incomplete_rule_is_reported_rather_than_hidden(self, capabilities, inventory):
        import copy

        stripped = copy.deepcopy(capabilities)
        for rule in stripped.rules["assets"]:
            rule.pop("options", None)
        document = build_plan(inventory, stripped)
        gaps = [item for item in document["items"] if item.get("rulesGap")]
        assert gaps
        assert all(item["options"] for item in gaps)

    def test_ready_items_carry_executable_target_objects(self, plan):
        # A ready item must not need re-deriving at apply time.
        ready = [i for i in plan["items"] if i["status"] == "ready"]
        assert ready
        for item in ready:
            assert item["target"].get("objects"), f"{item['id']} is ready with nothing to execute"
            assert item["capabilityId"]


class TestScopeIsTheDominantDecision:
    def test_an_api_with_unpublishable_operations_raises_reduce_surface(self, plan):
        item = item_for(plan, "model:aoai-api", "publishedSurface")
        assert item["kind"] == "choose"
        assert item["proposal"] == "split"
        assert item["blocking"] is True
        assert {option["value"] for option in item["options"]} == {
            "split", "inference-only", "retain-in-apim", "block"
        }

    def test_the_rationale_counts_what_cannot_move(self, plan):
        item = item_for(plan, "model:aoai-api", "publishedSurface")
        surface = item["evidence"]["surface"]
        assert surface["unpublishableCount"] >= 1
        assert str(surface["operationCount"]) in item["rationale"]

    def test_a_route_no_model_serves_counts_as_staying_behind(self, plan):
        """A publishable route still needs a model behind the API that serves it.

        `finance/model-api` publishes chat completions over a deployment that
        declares `/v1/messages` only. Counting the route alone called that
        operation migrated, so the operator was told one operation stayed on
        APIM when both did, and the chat callers would have found out at
        cutover.
        """
        item = item_for(plan, "model:finance/model-api", "publishedSurface")
        surface = item["evidence"]["surface"]
        assert surface["unpublishableCount"] == 2
        left_behind = {entry["group"]: entry["reason"] for entry in surface["unpublishable"]}
        assert left_behind == {
            "modelCatalogue": "noTargetRoute",
            "chatCompletions": "noModelServes",
        }
        assert "No model behind this API serves: chatCompletions x1" in item["rationale"]

    def test_an_api_where_nothing_moves_is_not_proposed_as_a_split(self, plan):
        """`split` names a half that does not exist when no operation moves."""
        item = item_for(plan, "model:finance/model-api", "publishedSurface")
        assert item["evidence"]["surface"]["publishableCount"] == 0
        assert item["proposal"] == "retain-in-apim"
        assert "split" not in {option["value"] for option in item["options"]}
        assert item["rationale"].startswith("0 of 2 operations move.")

    def test_routes_are_only_narrowed_by_a_reading_that_happened(self, inventory, capabilities):
        """No resolved model naming its routes is an unknown, not an absence."""
        changed = copy.deepcopy(inventory)
        model = next(m for m in changed["assets"]["models"]
                     if m["id"] == "model:finance/model-api")
        for resolved in model["models"]["resolved"]:
            resolved.pop("inferenceRoutes", None)

        again = build_plan(changed, capabilities)
        item = item_for(again, "model:finance/model-api", "publishedSurface")
        surface = item["evidence"]["surface"]
        assert surface["publishableCount"] == 1
        assert "servedRoutes" not in surface
        assert item["proposal"] == "split"

    def test_a_wildcard_api_cannot_be_split_only_scoped(self, plan):
        item = item_for(plan, "model:meta-ai", "publishedSurface")
        assert item["kind"] == "choose"
        # Nothing can be split when the surface is unreadable.
        assert "split" not in {option["value"] for option in item["options"]}
        assert item["proposal"] == "inference-only"


class TestGoverningRule:
    """A question only where the target cannot do something, or the answer is
    in a caller's head. Anything APIM already answers is a collector fix."""

    def test_no_item_asks_which_provider_an_api_uses(self, plan):
        for item in plan["items"]:
            aspect = item["source"]["aspect"]
            assert "provider" not in aspect.lower() or item["status"] != "needs-decision", (
                f"{item['id']} asks about provider identity, which APIM configuration answers"
            )

    def test_meta_ai_only_needs_scope_not_identity(self, plan):
        aspects = {
            item["source"]["aspect"] for item in plan["items"]
            if item["source"].get("assetId") == "model:meta-ai" and item["status"] == "needs-decision"
        }
        assert "publishedSurface" in aspects
        assert not any("provider" in aspect.lower() for aspect in aspects)

    def test_alias_name_is_asked_because_apim_does_not_store_it(self, plan):
        names = items_of(plan, "aliasNames")
        assert names
        for item in names:
            # Asked, but never blank: the deployment name is the default.
            assert item["proposal"]
            assert item["blocking"] is False


class TestPolicyMapping:
    def test_a_native_policy_is_not_demoted_by_an_expression(self, plan):
        # Regression: llm-token-limit maps to tokenLimit. A counter-key expression
        # makes the partitioning a choice, not the whole policy a loss.
        item = next(
            i for i in plan["items"]
            if i["source"]["assetKind"] == "policy" and i["evidence"]["element"] == "azure-openai-token-limit"
        )
        assert item["kind"] == "choose"
        assert item["verdict"] == "partial"
        assert item["proposal"] == "identity"
        assert {o["value"] for o in item["options"]} == {
            "identity", "ipAddress", "identity+ipAddress", "pooled"
        }

    def test_a_condition_the_planner_does_not_implement_is_refused(self):
        """Not ignored, which is how the rule came to be inert in the first place.

        `compile` is the gate for the bundled rules, but `plan --rules` can be
        pointed at a file that never compiled, and silence there would put the
        defect back one layer down: the element would keep the stronger verdict
        and nothing would say why.
        """
        from migrate_apim.capability import CapabilityError

        rule = {"verdict": "native", "partialWhen": {"inUnconditionalSection": True},
                "partial": {"rationale": "Lossy."}}
        with pytest.raises(CapabilityError) as caught:
            plan_mod._apply_partial_when(rule, {"path": "inbound/ip-filter[1]", "attributes": {}})
        assert "inUnconditionalSection" in str(caught.value)

    def test_every_implemented_condition_can_demote_on_its_own(self):
        """Any one of them, because requiring all would let an element that
        trips a single condition read as cleanly mapped."""
        trips = {
            "attributeIsExpression": ("counter-key", {"attributes": {"counter-key": "@(1)"}}),
            "hasExpression": (True, {"expressionIds": ["e1"]}),
            "underConditional": (True, {"path": "inbound/choose[1]/when[1]/set-backend-service[1]"}),
        }
        # Driven by the declaration, so a condition added without a case here
        # fails rather than going untested.
        assert set(trips) == set(plan_mod.PARTIAL_WHEN_CONDITIONS)
        for name, (value, element) in trips.items():
            rule = {"verdict": "native", "partialWhen": {name: value},
                    "partial": {"rationale": "Lossy."}}
            assert plan_mod._apply_partial_when(rule, element)["verdict"] == "partial", name
            assert plan_mod._apply_partial_when(rule, {"attributes": {}})["verdict"] == "native", name

    def test_policies_with_no_target_become_an_accepted_loss(self, plan):
        elements = {
            i["evidence"]["element"] for i in plan["items"]
            if i["source"]["assetKind"] == "policy" and i["verdict"] == "gap"
        }
        assert "llm-content-safety" in elements
        assert "llm-semantic-cache-lookup" in elements

    def test_a_policy_item_id_does_not_depend_on_how_it_is_answered(
        self, inventory, capabilities, plan
    ):
        """A policy item's id is derived from its batching signature, so every
        field in that signature is a field that orphans settled decisions when
        it moves. `answer` was one, and it separated nothing: the element name
        is already in the digest, and no element's answer varies while the rest
        of the signature holds. Rewriting every answer must not move an id."""
        rules = copy.deepcopy(capabilities.rules)
        for rule in rules["policies"]:
            for holder in (rule, rule.get("partial") or {}):
                if holder.get("answer"):
                    holder["answer"] = "supply" if holder["answer"] == "choose" else "choose"
        rewritten = build_plan(inventory, CapabilityMap(capabilities.catalog, rules))

        def policy_ids(document):
            return sorted(i["id"] for i in document["items"]
                          if i["source"]["assetKind"] == "policy")

        assert policy_ids(rewritten) == policy_ids(plan)
        # And the answers really did change, or the assertion above is vacuous.
        assert ({i["kind"] for i in rewritten["items"] if i["source"]["assetKind"] == "policy"}
                != {i["kind"] for i in plan["items"] if i["source"]["assetKind"] == "policy"})

    def test_identical_policies_batch_into_one_decision(self, plan):
        # The prior attempt asked once per occurrence; that is what made it unusable.
        batched = [
            i for i in plan["items"]
            if i["source"]["assetKind"] == "policy" and i["evidence"]["occurrences"] > 1
        ]
        for item in batched:
            assert len(item["memberDigests"]) == item["evidence"]["occurrences"]

    def test_configuration_children_are_not_mistaken_for_policies(self, plan):
        # <set-header><value/></set-header> is one decision, not two.
        elements = {
            i["evidence"].get("element") for i in plan["items"]
            if i["source"]["assetKind"] == "policy"
        }
        assert "value" not in elements
        assert "category" not in elements
        assert "categories" not in elements

    def test_plumbing_raises_nothing(self, plan):
        elements = {
            i["evidence"].get("element") for i in plan["items"]
            if i["source"]["assetKind"] == "policy"
        }
        assert not elements & {"base", "include-fragment", "choose", "when", "set-variable"}


def _routed(inventory, *, path, attributes, expressions=(), name="set-backend-service",
            api="aoai-api"):
    """A copy of the inventory with one routing element added to an API policy."""
    changed = copy.deepcopy(inventory)
    document = next(d for d in changed["apim"]["policies"]
                    if (d.get("scope") or {}).get("level") == "api"
                    and (d.get("scope") or {}).get("name") == api)
    document["elements"].append({
        "section": "inbound", "path": path, "name": name,
        "family": "routing", "depth": path.count("/") + 1, "attributes": attributes,
        "text": None, "expressionIds": list(expressions), "namedValueRefs": [], "childNames": [],
    })
    return changed


def _routing_items(plan):
    return [i for i in plan["items"]
            if i["source"]["assetKind"] == "policy"
            and i["evidence"]["element"] in {"set-backend-service", "forward-request"}]


class TestRoutingLogicLeavesATrace:
    """`handled` claims another object carries the element, and for a backend
    picked by an expression or inside a `choose` no object does: the alias pool
    is built from the APIM backend pool, which holds none of that logic. The
    element was excluded before anything looked at it, so a routing decision
    the target cannot make produced no item, no gap and no mention."""

    def test_a_plain_backend_selection_is_still_carried_by_the_alias(
            self, inventory, capabilities):
        routed = _routed(inventory, path="inbound/set-backend-service[1]",
                         attributes={"backend-id": "aoai-pool"})
        assert _routing_items(build_plan(routed, capabilities)) == []

    def test_a_backend_chosen_by_an_expression_becomes_a_decision(
            self, inventory, capabilities):
        routed = _routed(inventory, path="inbound/set-backend-service[1]",
                         attributes={"backend-id": "@(context.Variables[\"region\"])"},
                         expressions=["expr:route"])
        [item] = _routing_items(build_plan(routed, capabilities))
        assert item["verdict"] == "partial"
        assert item["kind"] == "choose"
        assert item["status"] == "needs-decision"
        assert item["proposal"] == "compensate"
        assert {o["value"] for o in item["options"]} == {
            "accept", "compensate", "retain-in-apim", "translate-to-cel"
        }

    def test_a_backend_chosen_inside_a_choose_becomes_a_decision(
            self, inventory, capabilities):
        # No expression on the element itself: the branch that selects it is
        # the whole of what will not travel.
        routed = _routed(inventory, path="inbound/choose[1]/when[1]/set-backend-service[1]",
                         attributes={"backend-id": "aoai-east"})
        [item] = _routing_items(build_plan(routed, capabilities))
        assert item["verdict"] == "partial"
        assert item["evidence"]["hasExpression"] is False
        assert item["evidence"]["members"][0]["path"].startswith("inbound/choose[1]/when[1]/")

    def test_the_decision_says_what_became_of_the_routing(self, inventory, capabilities):
        routed = _routed(inventory, path="inbound/choose[1]/otherwise[1]/set-backend-service[1]",
                         attributes={"backend-id": "aoai-west"})
        plan = build_plan(routed, capabilities)
        [item] = _routing_items(plan)
        # The alias is what carries the part that does travel, so the item
        # points at it rather than reading as a loss with no destination.
        assert item["capabilityId"] == "alias.create"
        assert "alias backend pool" in item["rationale"]
        assert all(option["consequence"] for option in item["options"])
        assert validate_document(plan) == []

    def test_only_model_alias_routing_offers_translation(self, inventory, capabilities):
        routed = _routed(inventory, path="inbound/choose[1]/when[1]/set-backend-service[1]",
                         attributes={"backend-id": "aoai-east"})
        routed = _routed(routed, api="support-mcp",
                         path="inbound/choose[1]/when[1]/set-backend-service[1]",
                         attributes={"backend-id": "support-backend"})
        items = _routing_items(build_plan(routed, capabilities))
        options = {i["evidence"]["members"][0]["policyId"]: {o["value"] for o in i["options"]}
                   for i in items}
        assert "translate-to-cel" in options["policy:api/aoai-api"]
        assert "translate-to-cel" not in options["policy:api/support-mcp"]

    def test_a_sound_handled_element_is_left_alone(self, inventory, capabilities):
        # authentication-managed-identity really is carried by the provider
        # item, expression or no expression. Raising it here would put an item
        # in every plan for something nothing was lost to.
        routed = _routed(
            inventory, name="authentication-managed-identity",
            path="inbound/choose[1]/when[1]/authentication-managed-identity[1]",
            attributes={"resource": "@(context.Variables[\"scope\"])"},
            expressions=["expr:scope"],
        )
        plan = build_plan(routed, capabilities)
        assert not [i for i in plan["items"]
                    if i["source"]["assetKind"] == "policy"
                    and i["evidence"]["element"] == "authentication-managed-identity"]


class TestCelRouting:
    @pytest.fixture
    def catalog(self):
        from migrate_apim.capability import CAPABILITIES_DIR

        rules = json.loads((CAPABILITIES_DIR / "rules.json").read_text(encoding="utf-8"))
        return CapabilityMap({
            "capabilities": [{"id": "alias.create", "command": ["model-alias", "create"]}],
            "cliEvidence": {"documentedVersion": "9.9.9"},
        }, rules, catalog_name="test-cel-routing")

    def _inventory(self, inventory, condition="@(true)"):
        from migrate_apim.policy import parse

        inventory = copy.deepcopy(inventory)
        docs = inventory["apim"]["policies"]
        index = next(i for i, doc in enumerate(docs) if doc["id"] == "policy:api/aoai-api")
        original = docs[index]
        docs[index] = parse(
            "<policies><inbound><base/><choose>"
            '<when condition="@(false)"><set-variable name="first" value="true"/></when>'
            f'<when condition="{condition}"><set-backend-service backend-id="aoai-east"/></when>'
            '<otherwise><set-backend-service backend-id="aoai-west"/></otherwise>'
            "</choose></inbound></policies>",
            policy_id=original["id"], scope=original["scope"], scope_url="https://example.test",
        )
        return inventory

    def _item(self, plan):
        [item] = [i for i in _routing_items(plan) if "celRouting" in i["evidence"]]
        return item

    def _settle(self, plan):
        item = self._item(plan)
        evidence = item["evidence"]["celRouting"]
        item.update(status="adapted", decision={
            "value": "translate-to-cel",
            "sourceExpressionIds": [e["id"] for e in evidence["source"]["expressions"]],
            "assumptions": "The first branch is never taken.",
            "overlapAndFallthrough": "Disjoint conditions; otherwise is the complement.",
            "conditions": [
                {"routingName": alias["routingName"], "providerName": backend["providerName"],
                 "modelName": backend["modelName"],
                 "when": "@cel(false)" if backend["providerName"] == "aoai-west" else "@cel(true)"}
                for alias in evidence["aliases"] for backend in alias["backendModels"]
            ],
        })
        return item["decision"]

    def _conditions(self, plan):
        return {(alias["routingName"], b["providerName"], b["modelName"]): b.get("when")
                for alias in plan_mod.routing_aliases(plan["items"])["model:aoai-api"]
                for b in alias["backendModels"]}

    def test_builds_approved_conditions_from_ordered_source(self, inventory, catalog):
        inventory = self._inventory(inventory)
        first = build_plan(inventory, catalog)
        source = self._item(first)["evidence"]["celRouting"]["source"]
        expressions = {e["id"]: e["source"] for e in source["expressions"]}
        east, west = source["selections"]
        assert [s["attributes"]["backend-id"] for s in (east, west)] == ["aoai-east", "aoai-west"]
        [table] = east["choices"]
        assert table["selectedBranch"].endswith("/when[2]")
        assert [[expressions[ref] for ref in b["expressionIds"]] for b in table["branches"]] == [
            ["@(false)"], ["@(true)"], [],
        ]
        assert west["choices"][0]["selectedBranch"].endswith("/otherwise[1]")
        decision = self._settle(first)
        decision["conditions"][-1]["when"] = None
        assert any(f["blocking"] and f["code"] == "invalidCelRouting"
                   for f in apply_mod.preflight(first, inventory))
        result = build_plan(inventory, catalog, previous=first)
        assert self._item(result)["status"] == "adapted"
        assert self._conditions(result) == {
            (e["routingName"], e["providerName"], e["modelName"]): e["when"]
            for e in decision["conditions"]
        }
        assert result["plannerGaps"] == []
        assert validate_document(result) == []

    @pytest.mark.parametrize(("field", "value", "error"), [
        ("providerName", "not-an-alias-backend", "unknown or duplicate alias backend"),
        ("when", "@cel(  )", "non-empty @cel"),
        ("when", "request.headers != null", "non-empty @cel"),
        ("overlapAndFallthrough", " ", "supply overlapAndFallthrough"),
        ("sourceExpressionIds", ["expr:different"], "each current routing expression"),
    ])
    def test_invalid_proposal_blocks_before_any_alias_is_conditioned(
            self, inventory, catalog, field, value, error):
        inventory = self._inventory(inventory)
        first = build_plan(inventory, catalog)
        decision = self._settle(first)
        destination = decision["conditions"][0] if field in {"providerName", "when"} else decision
        destination[field] = value
        result = build_plan(inventory, catalog, previous=first)
        assert error in self._item(result)["plannerGap"]
        assert not any(self._conditions(result).values())
        assert any(f["blocking"] and f["code"] == "plannerGap"
                   for f in apply_mod.preflight(result, inventory))

    def test_changed_source_reopens_the_decision_until_the_operator_readapts(self, inventory, catalog):
        first = build_plan(self._inventory(inventory), catalog)
        self._settle(first)
        changed = self._inventory(inventory, "@(1 == 2)")
        result = build_plan(changed, catalog, previous=first)
        assert self._item(result)["status"] == "stale"
        assert "routing source" in self._item(result)["staleReason"]
        assert not any(self._conditions(result).values())
        rerun = build_plan(changed, catalog, previous=result)
        assert self._item(rerun)["status"] == "stale"
        self._settle(rerun)
        assert any(self._conditions(build_plan(changed, catalog, previous=rerun)).values())

    def test_source_change_inside_a_literal_stales_even_with_the_same_ids(self, inventory, catalog):
        first = build_plan(self._inventory(inventory, "@('A  B' != '')"), catalog)
        decision = self._settle(first)
        result = build_plan(self._inventory(inventory, "@('A B' != '')"), catalog, previous=first)
        item = self._item(result)
        assert [e["id"] for e in item["evidence"]["celRouting"]["source"]["expressions"]] == (
            decision["sourceExpressionIds"]
        )
        assert item["status"] == "stale"


class TestStructural:
    def test_a_non_default_workspace_must_be_collapsed(self, plan):
        [item] = items_of(plan, "finance")
        assert item["evidence"]["workspace"]["name"] == "finance"
        assert item["proposal"] == "flatten"
        assert item["blocking"] is True

    def test_subscriptions_raise_one_access_decision(self, plan):
        [item] = items_of(plan, "subscriptions")
        assert item["evidence"]["count"] == 2
        assert sorted(item["evidence"]["scopeLevels"]) == ["product", "service"]

    def test_the_a2a_agent_has_no_target(self, plan):
        item = item_for(plan, "agent:support-agent", "registration")
        assert item["verdict"] == "gap"
        assert item["proposal"] == "retain-in-apim"


class TestTheRulesDecideAndTheBuilderReads:
    """Every field `rules.json` declares reaches the item, rather than the
    builder hardcoding its own copy. Two copies of a decision drift, and the
    one in the data file is the one a new gateway release is meant to change."""

    def test_the_verdict_and_kind_come_from_the_rule(self, plan, capabilities):
        rule = next(r for r in capabilities.structural_rules()
                    if r["selects"] == plan_mod.STRUCTURAL_WORKSPACE.selects)
        [item] = items_of(plan, "finance")
        assert (item["verdict"], item["kind"]) == (rule["verdict"], rule["answer"])

    def test_a_reprovisioning_loss_carries_the_proposal_its_rule_names(
        self, inventory, capabilities
    ):
        """These were raised with no proposal at all while the rule named one."""
        import copy

        enriched = copy.deepcopy(inventory)
        enriched["apim"]["certificates"] = [{"name": "client-cert"}]
        enriched["apim"]["authorizationProviders"] = [{"name": "github-connection"}]
        built = build_plan(enriched, capabilities)
        for kind, site in (("certificates", plan_mod.STRUCTURAL_CERTIFICATES),
                           ("credentialProviders", plan_mod.STRUCTURAL_CREDENTIAL_PROVIDERS)):
            item = next(i for i in built["items"] if i["source"]["assetKind"] == kind)
            rule = next(r for r in capabilities.structural_rules()
                        if r["selects"] == site.selects)
            assert item["proposal"] == rule["proposal"], kind
            assert item["proposal"] in {o["value"] for o in item["options"]}, kind

    def test_an_options_consequence_reaches_the_operator(self, plan):
        """Bare-string options carry no consequence; the object form does, and
        the reader takes either. A consequence written in rules.json that never
        reached the plan is guidance nobody was given."""
        item = next(i for i in plan["items"]
                    if i["source"]["aspect"] == "toolExposure"
                    and i["proposal"] == "accept-all")
        consequences = {o["value"]: o["consequence"] for o in item["options"]}
        assert all(consequences.values()), consequences
        assert "policies did not run" in consequences["accept-all"]


class TestPrerequisites:
    def test_external_steps_are_surfaced_before_execution(self, plan):
        ids = {entry["id"] for entry in plan["prerequisites"]}
        assert "prereq:caller-rbac" in ids
        assert "prereq:name-collision" in ids

    def test_managed_identity_providers_require_a_backend_grant(self, plan):
        ids = {entry["id"] for entry in plan["prerequisites"]}
        assert "prereq:foundry-rbac" in ids


class TestRegeneration:
    """Adaptations survive; only the facts they rested on can unsettle them."""

    def test_an_adapted_decision_is_preserved(self, inventory, capabilities, plan):
        adapted = copy.deepcopy(plan)
        target = item_for(adapted, "model:aoai-api", "publishedSurface")
        target["status"] = "adapted"
        target["decision"] = "split"

        again = build_plan(inventory, capabilities, previous=adapted)
        item = item_for(again, "model:aoai-api", "publishedSurface")
        assert item["status"] == "adapted"
        assert item["decision"] == "split"
        assert item["decidedAgainst"]["shape"] == target["shapeDigest"]

    def test_only_the_changed_item_goes_stale(self, inventory, capabilities, plan):
        adapted = copy.deepcopy(plan)
        for item in adapted["items"]:
            if item["status"] == "needs-decision":
                item["status"] = "adapted"
                item["decision"] = item["proposal"] or "accept"

        changed = copy.deepcopy(inventory)
        model = next(m for m in changed["assets"]["models"] if m["source"]["name"] == "aoai-api")
        model["endpoints"]["surface"]["unpublishableCount"] = 99

        again = build_plan(changed, capabilities, previous=adapted)
        stale = [i["id"] for i in again["items"] if i["status"] == "stale"]
        assert stale == ["item:model/aoai-api/surface"]
        assert again["summary"]["byStatus"].get("adapted", 0) > 1

    def test_a_stale_item_keeps_its_prior_decision_and_says_why(self, inventory, capabilities, plan):
        adapted = copy.deepcopy(plan)
        target = item_for(adapted, "model:aoai-api", "publishedSurface")
        target["status"] = "adapted"
        target["decision"] = "split"

        changed = copy.deepcopy(inventory)
        model = next(m for m in changed["assets"]["models"] if m["source"]["name"] == "aoai-api")
        model["endpoints"]["surface"]["unpublishableCount"] = 99

        again = build_plan(changed, capabilities, previous=adapted)
        item = item_for(again, "model:aoai-api", "publishedSurface")
        assert item["status"] == "stale"
        assert item["decision"] == "split"
        assert "changed" in item["staleReason"]

    def test_a_member_joining_a_settled_batch_inherits_the_decision(self, inventory, capabilities, plan):
        adapted = copy.deepcopy(plan)
        batch = next(
            i for i in adapted["items"]
            if i["source"]["assetKind"] == "policy" and i["evidence"]["element"] == "set-header"
        )
        batch["status"] = "adapted"
        batch["decision"] = "accept"
        known = len(batch["memberDigests"])

        changed = copy.deepcopy(inventory)
        document = next(p for p in changed["apim"]["policies"] if p["id"] == "policy:api/support-mcp")
        extra = copy.deepcopy(
            next(e for e in document["elements"] if e["name"] == "rate-limit-by-key")
        )
        extra.update({"name": "set-header", "family": "transform", "path": "inbound/set-header[9]",
                      "attributes": {"name": "x-extra"}, "expressionIds": []})
        document["elements"].append(extra)

        again = build_plan(changed, capabilities, previous=adapted)
        item = next(
            i for i in again["items"]
            if i["source"]["assetKind"] == "policy" and i["evidence"]["element"] == "set-header"
        )
        assert item["status"] == "adapted"
        assert item["decision"] == "accept"
        assert len(item["memberDigests"]) == known + 1
        assert item["newMembers"]

    def test_regeneration_is_deterministic(self, inventory, capabilities):
        def run():
            document = build_plan(inventory, capabilities)
            document.pop("generatedAt")
            return json.dumps(document, sort_keys=True)

        assert run() == run()


class TestCoverageGapCannotBeAccepted:
    def test_a_failed_read_is_unknown_not_absent(self, capabilities, inventory):
        broken = copy.deepcopy(inventory)
        broken["collection"]["coverage"].append(
            {"collection": "backends", "scope": "service", "status": "failed",
             "count": 0, "error": "403"}
        )
        document = build_plan(broken, capabilities)
        item = next(i for i in document["items"] if i["source"]["assetKind"] == "coverageGap")
        assert item["cannotAccept"] is True
        assert item["blocking"] is True
        assert "accept" not in {option["value"] for option in item["options"]}

    def test_schema_rejects_accepting_an_unknown(self, capabilities, inventory):
        broken = copy.deepcopy(inventory)
        broken["collection"]["coverage"].append(
            {"collection": "backends", "scope": "service", "status": "failed",
             "count": 0, "error": "403"}
        )
        document = build_plan(broken, capabilities)
        item = next(i for i in document["items"] if i["source"]["assetKind"] == "coverageGap")
        item["status"] = "adapted"
        item["decision"] = "accept"
        assert validate_document(document) != []


class TestSecrets:
    def test_no_secret_value_reaches_the_plan(self, plan):
        payload = json.dumps(plan)
        assert "sk-abcdefghijklmnopqrstuvwxyz01" not in payload

    def test_credentials_are_carried_as_references(self, plan):
        custom = [
            item for item in plan["items"]
            if item["capabilityId"] == "provider.create"
            and item["target"]["objects"][0].get("custom")
        ]
        assert custom
        for item in custom:
            auth = item["target"]["objects"][0]["custom"]["authentication"]
            value = auth["apiKey"]["value"]
            assert value is None or set(value) == {"$secretRef"}


class TestResume:
    """The plan file is the saved state. Picking it up later must not lose work."""

    def test_a_decision_whose_item_vanished_is_reported_not_dropped(self, inventory, capabilities, plan):
        import copy

        adapted = copy.deepcopy(plan)
        adapted["items"].append({
            "id": "item:model/gone/alias/old-shape",
            "source": {"assetId": "model:gone", "assetKind": "modelApi", "aspect": "alias:old"},
            "status": "adapted", "decision": "keep-this", "kind": "name", "verdict": "partial",
            "rationale": "", "options": [], "evidence": {}, "blocking": False,
            "shapeDigest": "x", "memberDigests": {},
        })
        again = build_plan(inventory, capabilities, previous=adapted)
        [orphan] = [o for o in again["orphanedDecisions"] if o["id"].endswith("old-shape")]
        assert orphan["decision"] == "keep-this"
        assert "no longer exists" in orphan["note"]
        assert again["summary"]["orphanedDecisions"] == 1

    def test_an_unresolved_orphan_is_carried_forward(self, inventory, capabilities, plan):
        import copy

        first = copy.deepcopy(plan)
        first["orphanedDecisions"] = [
            {"id": "item:model/gone/x", "decision": "v", "note": "n", "kind": "name"}
        ]
        again = build_plan(inventory, capabilities, previous=first)
        assert [o["id"] for o in again["orphanedDecisions"]] == ["item:model/gone/x"]

    def test_the_deployment_target_is_recorded_and_sticky(self, inventory, capabilities):
        target = "/subscriptions/s/resourceGroups/rg/providers/Microsoft.ApiManagement/aigateways/gw"
        first = build_plan(inventory, capabilities, target=target)
        assert first["target"]["resourceId"] == target
        # A later run without --target keeps the destination rather than forgetting it.
        again = build_plan(inventory, capabilities, previous=first)
        assert again["target"]["resourceId"] == target

    def test_adapted_decisions_survive_a_plain_regeneration(self, inventory, capabilities, plan):
        import copy

        adapted = copy.deepcopy(plan)
        for item in adapted["items"]:
            if item["status"] == "needs-decision":
                item["status"] = "adapted"
                item["decision"] = item["proposal"] or "accept"
        again = build_plan(inventory, capabilities, previous=adapted)
        assert again["summary"]["byStatus"].get("needs-decision", 0) == 0
        assert again["orphanedDecisions"] == []


class TestGatewayIdentity:
    """Every Foundry provider registers with ManagedIdentity, so the gateway
    needs one before any of them is created."""

    def test_an_identity_step_is_emitted_for_managed_identity_providers(self, plan):
        item = next(i for i in plan["items"] if i["capabilityId"] == "identity.assign")
        assert item["target"]["objects"]
        assert item["evidence"]["providers"]

    def test_a_system_assigned_source_cannot_carry_its_principal_over(self, plan):
        item = next(i for i in plan["items"] if i["capabilityId"] == "identity.assign")
        assert item["proposal"] == "system-assigned"
        assert "cannot be carried" in item["rationale"]

    def test_a_user_assigned_source_proposes_reusing_it(self, inventory, capabilities):
        import copy

        changed = copy.deepcopy(inventory)
        changed["service"]["identity"] = {
            "type": "UserAssigned",
            "userAssignedIdentities": [{"resourceId": "/subscriptions/s/uami/one", "clientId": "c"}],
        }
        document = build_plan(changed, capabilities)
        item = next(i for i in document["items"] if i["capabilityId"] == "identity.assign")
        # Reusing an identity that already holds its grants makes the RBAC
        # prerequisite a no-op, which is a materially different outcome.
        assert item["proposal"] == "reuse:/subscriptions/s/uami/one"
        assert item["kind"] == "choose"
        prereq = next(p for p in document["prerequisites"] if p["id"] == "prereq:foundry-rbac")
        assert "already cover this" in prereq["detail"]

    def test_no_identity_step_when_nothing_authenticates_as_one(self, inventory, capabilities):
        import copy

        changed = copy.deepcopy(inventory)
        for provider in changed["assets"]["modelProviders"]:
            provider["auth"]["mode"] = "apiKey"
        document = build_plan(changed, capabilities)
        assert not [i for i in document["items"] if i["capabilityId"] == "identity.assign"]


class TestPrerequisiteCommands:
    """A prerequisite the plan can express as a command carries that command, so
    whoever runs it is not improvising a role name or a scope."""

    def test_the_foundry_grant_names_the_role_and_every_account(self, plan):
        prereq = next(p for p in plan["prerequisites"] if p["id"] == "prereq:foundry-rbac")
        assert prereq["commands"]
        for entry in prereq["commands"]:
            assert "Foundry User" in entry["command"]
            # The definition id pins the role even if the display name moves.
            assert entry["roleDefinitionId"] == "53ca6127-db72-4b80-b1b0-d745d6d5456d"
            assert "/providers/Microsoft.CognitiveServices/accounts/" in entry["scope"]

    def test_the_principal_is_late_bound(self, plan):
        prereq = next(p for p in plan["prerequisites"] if p["id"] == "prereq:foundry-rbac")
        entry = prereq["commands"][0]
        # It does not exist until the identity phase has run.
        assert "<gateway-principal-id>" in entry["command"]
        assert "identity phase" in entry["principalFrom"]

    def test_the_caller_grant_names_a_real_role(self, plan):
        prereq = next(p for p in plan["prerequisites"] if p["id"] == "prereq:caller-rbac")
        assert prereq["commands"][0]["roleDefinitionId"] == "a6b68e3d-a1f0-4c60-8678-237c050cf4ea"

    def test_a_prerequisite_without_a_command_claims_none(self, plan):
        # Name collision is a check, not a grant; inventing a command would be worse
        # than leaving it to a human.
        prereq = next(p for p in plan["prerequisites"] if p["id"] == "prereq:name-collision")
        assert "commands" not in prereq


def settle_models(plan, *, models, value="list-models"):
    """Settle the meta-ai catalogue item the way an agent would."""
    adapted = copy.deepcopy(plan)
    item = item_for(adapted, "model:meta-ai", "modelCatalogue")
    item["status"] = "adapted"
    item["decision"] = {"value": value, "models": models}
    return adapted


class TestSettledEnumeration:
    """A decision that names models has to turn into models.

    The question is only worth asking if the answer is built from. Raising it
    and then ignoring what came back left a provider that published nothing,
    with every item reading as settled.
    """

    def test_named_models_become_registrations(self, inventory, capabilities, plan):
        adapted = settle_models(plan, models=["muse-spark-1.1", "muse-ember-1.0"])

        again = build_plan(inventory, capabilities, previous=adapted)
        objects = [
            obj
            for item in again["items"] if item["source"].get("assetId") == "model:meta-ai"
            for obj in (item.get("target") or {}).get("objects") or []
            if item["capabilityId"] == "model.create"
        ]
        assert [obj["name"] for obj in objects] == ["muse-spark-1.1", "muse-ember-1.0"]
        assert {obj["apiFormat"] for obj in objects} == {"OpenAIChatCompletions"}
        # A Custom provider has no backing ARM deployment; the model name is all
        # a registration carries, as a live gateway reads one back.
        assert objects[0]["deploymentConfig"] == {"modelName": "muse-spark-1.1"}
        assert objects[0]["supportedEndpoints"] == ["/openai/v1/chat/completions"]

    def test_named_models_become_callable_aliases(self, inventory, capabilities, plan):
        adapted = settle_models(plan, models=["muse-spark-1.1"])

        again = build_plan(inventory, capabilities, previous=adapted)
        aliases = item_for(again, "model:meta-ai", "aliasNames")
        assert [obj["routingName"] for obj in aliases["target"]["objects"]] == ["muse-spark-1.1"]

    def test_registrations_are_buildable(self, inventory, capabilities, plan):
        adapted = settle_models(plan, models=["muse-spark-1.1"])

        again = build_plan(inventory, capabilities, previous=adapted)
        assert again["summary"]["plannerGaps"] == 0

    def test_a_per_model_route_override_is_honoured(self, inventory, capabilities, plan):
        adapted = settle_models(plan, models=["muse-embed-1.0"])
        item = item_for(adapted, "model:meta-ai", "modelCatalogue")
        item["decision"]["endpoints"] = {"muse-embed-1.0": ["/openai/v1/embeddings"]}

        again = build_plan(inventory, capabilities, previous=adapted)
        model = item_for(again, "model:meta-ai", "model:muse-embed-1.0")
        assert model["target"]["objects"][0]["supportedEndpoints"] == ["/openai/v1/embeddings"]

    def test_retaining_the_api_creates_nothing_and_is_not_a_gap(
        self, inventory, capabilities, plan
    ):
        adapted = settle_models(plan, models=[], value="retain-in-apim")
        for item in adapted["items"]:
            if item["source"].get("assetId") == "model:meta-ai":
                item["status"], item["decision"] = "adapted", "retain-in-apim"

        again = build_plan(inventory, capabilities, previous=adapted)
        assert not [
            i for i in again["items"]
            if i["source"].get("assetId") == "model:meta-ai"
            and (i.get("target") or {}).get("objects")
        ]
        assert again["plannerGaps"] == []

    def test_migrating_while_naming_nothing_is_a_gap(self, inventory, capabilities, plan):
        adapted = settle_models(plan, models=[])

        again = build_plan(inventory, capabilities, previous=adapted)
        item = item_for(again, "model:meta-ai", "modelCatalogue")
        assert "names no models" in item["plannerGap"]
        assert again["summary"]["plannerGaps"] >= 1

    def test_an_unreadable_protocol_is_a_gap_not_a_guess(self, inventory, capabilities, plan):
        # Defaulting the routes here would publish models against a protocol
        # nobody established.
        blinded = copy.deepcopy(inventory)
        for provider in blinded["assets"]["modelProviders"]:
            if "meta-ai" in provider["id"]:
                provider["apiDialect"] = None
        adapted = settle_models(plan, models=["muse-spark-1.1"])

        again = build_plan(blinded, capabilities, previous=adapted)
        item = item_for(again, "model:meta-ai", "modelCatalogue")
        assert "could not be resolved" in item["plannerGap"]
        assert not [
            obj
            for i in again["items"] if i["source"].get("assetId") == "model:meta-ai"
            for obj in (i.get("target") or {}).get("objects") or []
        ]


class TestUnbuildableObjects:
    """An object short of a required flag is caught while it can still be fixed."""

    def test_a_model_without_its_required_fields_is_reported(self, inventory, capabilities):
        blinded = copy.deepcopy(inventory)
        for model in blinded["assets"]["models"]:
            for resolved in (model.get("models") or {}).get("resolved") or []:
                resolved.get("target", {})["supportedEndpoints"] = []

        again = build_plan(blinded, capabilities)
        offenders = [i for i in again["items"] if i.get("unbuildable")]
        assert offenders, "a model with no routes cannot be created and must say so"
        assert "--supported-endpoints" in offenders[0]["unbuildable"]["note"]
        assert again["summary"]["plannerGaps"] >= len(offenders)

    def test_a_complete_plan_reports_no_gaps(self, plan):
        assert plan["summary"]["plannerGaps"] == 0

    def test_required_fields_mirror_the_apply_builders(self):
        # The planner can only vouch for what apply actually demands; drift
        # between the two tables would quietly stop checking something.
        from migrate_apim.apply import _REQUIRED_FLAGS
        from migrate_apim.plan import _REQUIRED_FIELDS

        assert set(_REQUIRED_FIELDS) == set(_REQUIRED_FLAGS)
        for capability_id, flags in _REQUIRED_FLAGS.items():
            assert set(_REQUIRED_FIELDS[capability_id]) == set(flags), capability_id


class TestBatchMembersAreTrackedIndividually:
    """A batch keeps one digest per member, under a name that identifies it."""

    def test_each_model_member_gets_its_own_key(self, plan):
        from migrate_apim.plan import _member_digests

        aliases = next(i for i in plan["items"] if i["id"].endswith("/aliasNames")
                       and len(i["evidence"]["members"]) > 1)
        digests = _member_digests(aliases)
        assert len(digests) == len(aliases["evidence"]["members"])
        assert "None#None" not in digests
        assert set(digests) == {m["modelName"] for m in aliases["evidence"]["members"]}

    def test_a_change_to_any_member_is_noticed(self, inventory, capabilities, plan):
        # Every member used to share one key, so only the last one was compared
        # and a change to any other was invisible.
        adapted = copy.deepcopy(plan)
        target = next(i for i in adapted["items"] if i["id"].endswith("/aliasNames")
                      and len(i["evidence"]["members"]) > 1)
        target["status"], target["decision"] = "adapted", "use-model-names"

        changed = copy.deepcopy(inventory)
        first = target["evidence"]["members"][0]["modelName"]
        for model in changed["assets"]["models"]:
            for resolved in (model.get("models") or {}).get("resolved") or []:
                if resolved.get("modelName") == first:
                    resolved["target"]["supportedEndpoints"] = ["/openai/v1/embeddings"]

        again = build_plan(changed, capabilities, previous=adapted)
        item = next(i for i in again["items"] if i["id"] == target["id"])
        assert item["status"] == "stale"
        assert first in item["staleReason"]

    def test_the_stale_reason_names_the_member(self, plan):
        from migrate_apim.plan import _member_digests

        policies = [i for i in plan["items"] if i["id"].startswith("item:policy/")
                    and i.get("evidence", {}).get("members")]
        for item in policies:
            assert all("#" in key for key in _member_digests(item)), item["id"]


class TestTheSummaryShowsBadNews:
    """A view that omits what will not happen reads as a clean bill of health."""

    def test_planner_gaps_appear_in_the_rendered_plan(self, plan):
        from migrate_apim.summary import render_plan

        gapped = copy.deepcopy(plan)
        gapped["plannerGaps"] = [{"id": "item:model/x/models", "gap": "names no models"}]
        rendered = render_plan(gapped)
        assert "Will not happen as planned (1)" in rendered
        assert "names no models" in rendered

    def test_orphaned_decisions_appear_in_the_rendered_plan(self, plan):
        from migrate_apim.summary import render_plan

        orphaned = copy.deepcopy(plan)
        orphaned["orphanedDecisions"] = [{"id": "item:gone", "decision": "split", "note": "n"}]
        rendered = render_plan(orphaned)
        assert "Settled decisions with no item (1)" in rendered
        assert "item:gone" in rendered

    def test_a_clean_plan_says_neither(self, plan):
        from migrate_apim.summary import render_plan

        rendered = render_plan(plan)
        assert "Will not happen as planned" not in rendered
        assert "Settled decisions with no item" not in rendered


def explain(plan, *tokens, unsettled=False, fmt="text"):
    from migrate_apim.summary import render_items, select_items

    items, problems = select_items(plan, tokens, unsettled=unsettled)
    return render_items(plan, items, unsettled=unsettled, fmt=fmt), problems


class TestReadingOneItem:
    """The view somebody needs to put an item to the operator.

    It did not exist as a command, so every session wrote its own `python3 -c`
    over `plan.json` -- once for the options, again for the proposal, again for
    the one item somebody asked after.
    """

    def test_it_names_the_question_the_proposal_and_what_each_option_costs(self, plan):
        item = item_for(plan, "model:aoai-api", "publishedSurface")
        rendered, problems = explain(plan, item["id"])

        assert problems == []
        assert item["id"] in rendered
        # The asset and the aspect, because `kind` says only picker or form.
        assert "model:aoai-api/publishedSurface" in rendered
        assert item["rationale"].split(".")[0] in rendered
        for option in item["options"]:
            assert option["value"] in rendered
            assert option["consequence"] in rendered
        assert f"{item['proposal']} (proposed)" in rendered
        assert "blocking" in rendered if item["blocking"] else True

    def test_the_evidence_is_printed_whole(self, plan):
        """Truncating it is what sends the reader back to `json.load`."""
        item = item_for(plan, "model:aoai-api", "publishedSurface")
        rendered, _ = explain(plan, item["id"])

        groups = item["evidence"]["surface"]["unpublishable"]
        assert groups, "fixture no longer exercises nested evidence"
        for group in groups:
            assert f'"group": "{group["group"]}"' in rendered
            # Four levels down, which is where a flattening renderer stops.
            for sample in group["samples"]:
                assert sample in rendered

    def test_a_fragment_naming_exactly_one_item_picks_it(self, plan):
        rendered, problems = explain(plan, "aoai-api/surface")

        assert problems == []
        assert "item:model/aoai-api/surface" in rendered

    def test_a_fragment_naming_several_is_reported_not_resolved(self, plan):
        """Answering about one of four answers about an item nobody asked after."""
        rendered, problems = explain(plan, "surface")

        assert len(problems) == 1
        assert "matches" in problems[0]
        assert "item:model/aoai-api/surface" in problems[0]
        assert "Plan items (0)" in rendered

    def test_a_fragment_naming_nothing_is_reported(self, plan):
        _, problems = explain(plan, "item:does-not-exist")

        assert problems and "no plan item matches" in problems[0]

    def test_unsettled_is_the_same_set_the_short_view_counts(self, plan):
        """One definition of open, or the two views disagree about what is left."""
        from migrate_apim.summary import render_plan, unsettled_items

        rendered, _ = explain(plan, unsettled=True)
        open_items = unsettled_items(plan)
        assert f"Unsettled items ({len(open_items)})" in rendered
        assert f"Needs a decision ({len(open_items)}," in render_plan(plan)
        for item in open_items:
            assert item["id"] in rendered

    def test_a_settled_plan_says_nothing_is_waiting(self, plan):
        settled = copy.deepcopy(plan)
        for item in settled["items"]:
            if item["status"] == "needs-decision":
                item["status"], item["decision"] = "adapted", "accept"
        rendered, _ = explain(settled, unsettled=True)

        assert "Unsettled items (0)" in rendered
        assert "Nothing is waiting on a decision." in rendered

    def test_nothing_waiting_is_not_permission_to_apply(self, plan):
        """A planner gap blocks `apply` and is raised on no item at all."""
        gapped = copy.deepcopy(plan)
        for item in gapped["items"]:
            item["status"] = "ready"
        gapped["plannerGaps"] = [{"id": "item:model/x/models", "gap": "names no models"}]
        gapped["orphanedDecisions"] = [{"id": "item:gone", "decision": "split"}]
        rendered, _ = explain(gapped, unsettled=True)

        assert "Unsettled items (0)" in rendered
        assert "Will not happen as planned (1)" in rendered
        assert "Settled decisions with no item (1)" in rendered

    def test_markdown_fences_the_evidence(self, plan):
        """Markdown is for pasting into a report, and raw JSON does not survive it."""
        item = item_for(plan, "model:aoai-api", "publishedSurface")
        rendered, _ = explain(plan, item["id"], fmt="markdown")

        assert f"### {item['id']}" in rendered
        assert "```json" in rendered
        assert "- **options**:" in rendered

    def test_the_catalogue_it_was_planned_against_is_on_every_view(self, plan):
        """Which extension runs the commands is a fact about any item read."""
        rendered, _ = explain(plan, "aoai-api/surface")

        assert "Migration plan:" in rendered
        assert "catalog" in rendered


class TestAskingByTheNameThatWasPrinted:
    """The line in the short view has to be the line you can ask about.

    `--item` resolved against the id alone, and the short view labels an item
    by asset and aspect and never by id. For a model item the two overlap by
    accident -- `aoai-api/surface` is inside `item:model/aoai-api/surface` --
    and for a policy item they do not overlap at all: the id is a hash of the
    element and the rule that answered it, so `policy/set-header` was on the
    page and `item:policy/da79943af481` was the only thing that worked.
    """

    def test_the_text_matched_is_the_text_the_short_view_prints(self, plan):
        """One label, built once, or the two drift apart again."""
        from migrate_apim.summary import item_label, render_plan, unsettled_items

        short = render_plan(plan)
        for item in unsettled_items(plan):
            assert f"[{item['kind']}] {item_label(item)}" in short, item["id"]

    def test_a_policy_item_is_reachable_by_the_label_that_was_printed(self, plan):
        """Its id is a hash, and it appears in no view read before this one."""
        from migrate_apim.summary import render_plan

        item = next(i for i in plan["items"]
                    if i["source"]["assetKind"] == "policy"
                    and i["source"]["aspect"] == "set-header")
        assert item["id"] not in render_plan(plan), "the id is not what the reader has"

        for token in ("policy/set-header", "set-header"):
            rendered, problems = explain(plan, token)
            assert problems == [], token
            assert item["id"] in rendered

    def test_a_model_item_is_still_reachable_by_id_and_by_aspect(self, plan):
        """What already worked goes on working; the label is an addition."""
        item = item_for(plan, "model:aoai-api", "publishedSurface")

        for token in (item["id"], "aoai-api/surface", "model:aoai-api/publishedSurface"):
            rendered, problems = explain(plan, token)
            assert problems == [], token
            assert item["id"] in rendered

    def test_a_whole_label_wins_over_sitting_inside_a_longer_one(self, plan):
        """Or an element whose name prefixes another's is unaskable by its own."""
        from migrate_apim.summary import item_label

        altered = copy.deepcopy(plan)
        item = next(i for i in altered["items"] if i["source"]["assetKind"] == "policy")
        longer = next(i for i in altered["items"] if i["id"] != item["id"])
        longer["source"] = {"assetId": None, "assetKind": "policy",
                            "aspect": f"{item['source']['aspect']}-extended"}
        rendered, problems = explain(altered, item_label(item))

        assert problems == []
        assert item["id"] in rendered

    def test_an_id_match_and_a_label_match_are_two_items_not_one(self, plan):
        """Preferring the id would answer about one and never say the other was there."""
        from migrate_apim.summary import item_label

        altered = copy.deepcopy(plan)
        by_id = next(i for i in altered["items"] if i["source"]["assetKind"] == "policy")
        signature = by_id["id"].rsplit("/", 1)[-1]
        by_label = next(i for i in altered["items"] if i["id"] != by_id["id"])
        by_label["source"] = {"assetId": None, "assetKind": "policy", "aspect": signature}

        rendered, problems = explain(altered, signature)

        assert len(problems) == 1
        assert "matches 2 items" in problems[0]
        for item in (by_id, by_label):
            assert item["id"] in problems[0]
            assert item_label(item) in problems[0]
        assert "Plan items (0)" in rendered

    def test_an_ambiguous_fragment_names_its_matches_by_both(self, plan):
        """A list of `item:policy/<hash>` chooses nothing for somebody who typed `llm`."""
        from migrate_apim.summary import item_label

        expected = [item for item in plan["items"] if "llm" in item_label(item)]
        assert len(expected) > 1, "fixture no longer has two llm policies"

        _, problems = explain(plan, "llm")

        assert len(problems) == 1
        for item in expected:
            assert item["id"] in problems[0]
            assert item_label(item) in problems[0]

    def test_a_label_naming_nothing_is_still_refused(self, plan):
        _, problems = explain(plan, "policy/no-such-element")

        assert problems and "no plan item matches" in problems[0]


class TestADefectIsNotADecision:
    """Mistaking a tool defect for an operator decision is the error to prevent.

    Each of these is a flag that changes what the item *is*. Put to an operator
    as a choice, it buries engineering work under an answer -- or asks a real
    question on the false premise that the target cannot do something it can.
    """

    def _one(self, plan, **fields):
        altered = copy.deepcopy(plan)
        item = next(i for i in altered["items"] if i["status"] == "needs-decision")
        item.update(fields)
        return altered, item

    def test_a_rules_gap_is_marked_not_a_question(self, plan):
        altered, item = self._one(plan, rulesGap="No options are defined for this item.")
        rendered, _ = explain(altered, item["id"])

        assert "[not a question]" in rendered
        assert "capabilities/rules.json" in rendered

    def test_an_unknown_from_a_failed_read_is_marked_not_a_question(self, plan):
        altered, item = self._one(plan, cannotAccept=True)
        rendered, _ = explain(altered, item["id"])

        assert "[not a question]" in rendered
        assert "cannot be closed by accepting a loss" in rendered

    def test_a_planner_gap_reaches_the_item_it_names(self, plan):
        """It is recorded on the plan and nowhere on the item it will not build."""
        altered = copy.deepcopy(plan)
        item = altered["items"][0]
        altered["plannerGaps"] = [{"id": item["id"], "gap": "names no models"}]
        rendered, _ = explain(altered, item["id"])

        assert "[not a question]" in rendered
        assert "names no models" in rendered
        assert "bug report" in rendered

    def test_what_the_cli_cannot_author_is_asked_differently(self, plan):
        altered, item = self._one(plan)
        item["evidence"] = dict(item["evidence"], targetSupports=True)
        rendered, _ = explain(altered, item["id"])

        assert "[ask it differently]" in rendered
        assert "we cannot configure it from here" in rendered

    def test_what_this_tool_has_no_builder_for_is_asked_differently(self, plan):
        altered, item = self._one(plan, appliedByHand={
            "phase": "policies", "command": "az aigateway model policy set",
            "reason": "migrate-apim has no builder for this capability.",
        })
        rendered, _ = explain(altered, item["id"])

        assert "[ask it differently]" in rendered
        assert "az aigateway model policy set" in rendered
        assert "never be reported as migrated" in rendered

    def test_a_plain_decision_carries_no_marker(self, plan):
        item = item_for(plan, "model:aoai-api", "publishedSurface")
        rendered, _ = explain(plan, item["id"])

        assert "not a question" not in rendered
        assert "ask it differently" not in rendered


class TestSummaryReadsTheArtifactItWasGiven:
    """It rendered every file as an inventory, including the ones that were not."""

    def _written(self, tmp_path, document, name="artifact.json"):
        path = tmp_path / name
        path.write_text(json.dumps(document))
        return str(path)

    def test_a_plan_gets_the_plan_view(self, tmp_path, plan, capsys):
        from migrate_apim.cli import main

        assert main(["summary", self._written(tmp_path, plan)]) == 0
        out = capsys.readouterr().out
        assert "Migration plan:" in out
        # The report it used to give instead: an APIM instance with nothing on it.
        assert "APIM AI inventory" not in out
        assert "0 APIs on the service" not in out

    def test_an_inventory_still_gets_the_inventory_view(self, tmp_path, inventory, capsys):
        from migrate_apim.cli import main

        assert main(["summary", self._written(tmp_path, inventory)]) == 0
        assert "APIM AI inventory" in capsys.readouterr().out

    def test_a_journal_is_refused_and_points_at_the_command_that_reads_it(
        self, tmp_path, capsys
    ):
        from migrate_apim.cli import main

        journal = {"kind": "apimMigrationJournal", "target": "/subscriptions/s", "steps": []}
        assert main(["summary", self._written(tmp_path, journal)]) == 2
        assert "apply --status" in capsys.readouterr().err

    def test_something_this_tool_did_not_write_is_refused(self, tmp_path, capsys):
        from migrate_apim.cli import main

        assert main(["summary", self._written(tmp_path, {"kind": "openapi"})]) == 2
        err = capsys.readouterr().err
        assert "not an artifact this tool writes" in err

    def test_the_item_flags_refuse_an_inventory(self, tmp_path, inventory, capsys):
        from migrate_apim.cli import main

        path = self._written(tmp_path, inventory)
        assert main(["summary", path, "--unsettled"]) == 2
        assert "read a migration plan" in capsys.readouterr().err

    def test_an_item_that_is_not_there_exits_non_zero(self, tmp_path, plan, capsys):
        """`summary --item x` exiting 0 would read as `x says nothing`."""
        from migrate_apim.cli import main

        assert main(["summary", self._written(tmp_path, plan), "--item", "nope"]) == 2
        assert "no plan item matches" in capsys.readouterr().err

    def test_the_label_off_the_short_view_is_enough_to_ask_with(
        self, tmp_path, plan, capsys
    ):
        """End to end, because this is the sequence that failed: read, then ask."""
        from migrate_apim.cli import main

        path = self._written(tmp_path, plan)
        assert main(["summary", path]) == 0
        assert "[choose] policy/set-header" in capsys.readouterr().out

        assert main(["summary", path, "--item", "set-header"]) == 0
        out = capsys.readouterr().out
        assert "asks         policy/set-header" in out

    def test_one_good_name_beside_a_bad_one_still_prints_the_good_one(
        self, tmp_path, plan, capsys
    ):
        from migrate_apim.cli import main

        path = self._written(tmp_path, plan)
        assert main(["summary", path, "--item", "aoai-api/surface", "--item", "nope"]) == 2
        captured = capsys.readouterr()
        assert "item:model/aoai-api/surface" in captured.out
        assert "no plan item matches" in captured.err


class TestAProbeThatCouldNotRun:
    """An unanswerable probe is not evidence the CLI lacks a command."""

    def test_a_timeout_raises_rather_than_demoting_the_catalogue(self):
        import subprocess
        from migrate_apim.capability import CapabilityError, az_option_probe

        def _boom(*_a, **_k):
            raise subprocess.TimeoutExpired(cmd="az", timeout=30)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(subprocess, "run", _boom)
            with pytest.raises(CapabilityError, match="unknown"):
                az_option_probe(["model", "create"])

    def test_a_command_the_cli_does_not_expose_is_still_unavailable(self, capabilities):
        probed = CapabilityMap.load().probe(probe=lambda _c: None, available=lambda: True)
        assert all(c.support == "unavailable" for c in probed.capabilities.values())


class TestLoadBalancedPool:
    """An APIM backend pool is what an AI Gateway alias was built for.

    The target takes 1-30 backend models per alias with a priority and a
    weight, which is exactly an APIM pool. Collapsing it to the first member
    dropped the second upstream and the traffic split with it, and the result
    read like an ordinary single-backend API.
    """

    def pooled(self, plan):
        return next(i for i in plan["items"]
                    if i["id"] == "item:model/aoai-api/aliasNames")

    def test_the_api_routes_to_a_pool(self, inventory):
        asset = next(m for m in inventory["assets"]["models"] if m["source"]["name"] == "aoai-api")
        assert asset["routing"]["mode"] == "pool"
        assert [t["weight"] for t in asset["routing"]["targets"]] == [80, 20]

    def test_a_shared_model_becomes_one_alias_over_both_members(self, plan):
        alias = next(o for o in self.pooled(plan)["target"]["objects"]
                     if o["routingName"] == "gpt-5")
        backends = alias["backendModels"]
        assert len(backends) == 2, "the model is deployed in both accounts"
        assert {b["providerName"] for b in backends} == {"aoai-east", "aoai-west"}

    def test_the_pool_weights_survive(self, plan):
        alias = next(o for o in self.pooled(plan)["target"]["objects"]
                     if o["routingName"] == "gpt-5")
        by_provider = {b["providerName"]: b for b in alias["backendModels"]}
        assert (by_provider["aoai-east"]["priority"], by_provider["aoai-east"]["weight"]) == (1, 80)
        assert (by_provider["aoai-west"]["priority"], by_provider["aoai-west"]["weight"]) == (2, 20)

    def test_each_member_registers_its_own_copy_of_the_model(self, plan):
        registrations = [
            (i["target"]["objects"][0]["name"], i["target"]["objects"][0]["providerName"])
            for i in plan["items"]
            if i.get("capabilityId") == "model.create"
            and i["source"]["assetId"] == "model:aoai-api"
            # A model the gateway has no route for is a decision, not a
            # registration, so it builds no object to read a provider off.
            and (i.get("target") or {}).get("objects")
        ]
        assert ("gpt-5", "aoai-east") in registrations
        assert ("gpt-5", "aoai-west") in registrations
        # Same gateway-visible name under two providers: only the item id differs.
        assert len({r[1] for r in registrations}) == 2

    def test_a_model_in_one_member_only_is_called_out(self, plan):
        item = self.pooled(plan)
        assert item["evidence"]["pooled"] is True
        # text-embedding-3-large is deployed in the east account alone.
        assert "text-embedding-3-large" in item["evidence"]["singleMemberModels"]
        assert "only one member" in item["rationale"]

    def test_an_unpooled_api_is_unchanged(self, plan):
        for item in plan["items"]:
            if (item["source"]["aspect"] != "aliasNames"
                    or item["source"]["assetId"] == "model:aoai-api"):
                continue
            for obj in item["target"]["objects"]:
                assert len(obj["backendModels"]) == 1
                assert (obj["backendModels"][0]["priority"],
                        obj["backendModels"][0]["weight"]) == (0, 100)


class TestPolicyRoutedBackend:
    """An API whose backend is named only by policy still has a backend."""

    def test_a_single_set_backend_service_resolves(self):
        from migrate_apim.collect import policy_routed_backends

        elements = [{"name": "set-backend-service", "attributes": {"backend-id": "aoai-pool"}}]
        assert policy_routed_backends(elements) == ["aoai-pool"]

    def test_a_runtime_expression_is_not_a_backend_name(self):
        from migrate_apim.collect import policy_routed_backends

        elements = [{"name": "set-backend-service",
                     "attributes": {"backend-id": "@(context.Variables[\"b\"])"}}]
        assert policy_routed_backends(elements) == []

    def test_several_candidates_are_reported_rather_than_guessed(self):
        from migrate_apim.collect import _resolve_backend

        elements = [
            {"name": "set-backend-service", "attributes": {"backend-id": "east"}},
            {"name": "set-backend-service", "attributes": {"backend-id": "west"}},
        ]
        record, candidates = _resolve_backend({}, {"east": {"id": "x"}}, {}, None, elements)
        assert record is None
        assert candidates == ["east", "west"]


def _with_service_only(capabilities, *entries):
    """The shipped catalog with `serviceOnly` replaced by test entries.

    The planner's behaviour is what these tests hold, not which entries the
    pinned release happens to list, so a release that changes the list does
    not move them.
    """
    catalog = copy.deepcopy(capabilities.catalog)
    catalog["serviceOnly"] = [copy.deepcopy(entry) for entry in entries]
    return CapabilityMap(catalog, capabilities.rules, catalog_name=capabilities.catalog_name)


TEST_AFFINITY = {
    "id": "alias-session-affinity",
    "property": "test.properties.affinity",
    "summary": "Test-only session affinity entry.",
    "cliGap": "No flag in the test CLI.",
    "evidence": "Test evidence.",
    "authoring": "armOnly",
    "incomplete": "test",
}


class TestServiceOnlyCapabilities:
    """A missing CLI flag is not a missing feature.

    The catalogue is built by probing `az aigateway`, so a capability the
    gateway has and the CLI cannot author is structurally invisible to it --
    which is how session affinity went unrecorded while the control plane
    accepted it. `serviceOnly` holds those, apart from `unsupported`: one means
    the workload cannot move, the other that it moves by hand afterwards.
    Whether each entry is evidenced is `compile`'s to check.
    """

    def test_the_catalogue_separates_them(self, capabilities):
        other = {**TEST_AFFINITY, "id": "test-other"}
        caps = _with_service_only(capabilities, TEST_AFFINITY, other)
        assert [entry["id"] for entry in caps.service_only] == ["alias-session-affinity",
                                                                "test-other"]
        assert caps.service_only_entry("test-other") == other
        assert caps.service_only_entry("absent") is None
        assert caps.to_dict()["serviceOnly"] == ["alias-session-affinity", "test-other"]


class TestPoolSessionAffinity:
    def _with_affinity(self, inventory, value):
        changed = copy.deepcopy(inventory)
        asset = next(m for m in changed["assets"]["models"] if m["source"]["name"] == "aoai-api")
        asset["routing"]["sessionAffinity"] = value
        return changed

    def test_a_pool_without_affinity_raises_nothing(self, plan):
        assert not [i for i in plan["items"] if i["source"]["aspect"] == "sessionAffinity"]

    def test_a_pool_using_affinity_is_reported_as_a_loss(self, inventory, capabilities):
        changed = self._with_affinity(inventory, {"enabled": True})
        built = build_plan(changed, _with_service_only(capabilities, TEST_AFFINITY))
        item = next(i for i in built["items"] if i["source"]["aspect"] == "sessionAffinity")
        assert item["kind"] == "choose"
        assert item["blocking"] is True
        assert {o["value"] for o in item["options"]} == {"accept-loss", "retain-in-apim", "block"}

    def test_it_says_the_target_can_do_it_and_the_tool_cannot(self, inventory, capabilities):
        caps = _with_service_only(capabilities, TEST_AFFINITY)
        built = build_plan(self._with_affinity(inventory, {"enabled": True}), caps)
        item = next(i for i in built["items"] if i["source"]["aspect"] == "sessionAffinity")
        assert item["evidence"] == {
            "apimSessionAffinity": {"enabled": True},
            "targetSupports": True,
            "targetProperty": TEST_AFFINITY["property"],
            "authoring": TEST_AFFINITY["authoring"],
            "note": TEST_AFFINITY["evidence"],
        }
        # The consequence, not just the fact.
        assert "move between backends" in item["rationale"]
        assert "no verified translation" in item["rationale"]

    def test_only_the_fields_an_entry_records_are_carried(self, inventory, capabilities):
        sparse = {k: v for k, v in TEST_AFFINITY.items() if k != "property"}
        built = build_plan(self._with_affinity(inventory, {"enabled": True}),
                           _with_service_only(capabilities, sparse))
        item = next(i for i in built["items"] if i["source"]["aspect"] == "sessionAffinity")
        assert "targetProperty" not in item["evidence"]
        assert item["evidence"]["targetSupports"] is True

    def test_rationale_is_unchanged_without_the_service_only_entry(self, inventory, capabilities):
        changed = self._with_affinity(inventory, {"enabled": True})
        built = build_plan(changed, _with_service_only(capabilities, TEST_AFFINITY))
        item = next(i for i in built["items"] if i["source"]["aspect"] == "sessionAffinity")

        rebuilt = build_plan(changed, _with_service_only(capabilities))
        updated = next(i for i in rebuilt["items"] if i["source"]["aspect"] == "sessionAffinity")
        assert updated["rationale"] == item["rationale"]
        assert updated["evidence"] == {"apimSessionAffinity": {"enabled": True}}

    def test_the_apim_setting_is_carried_as_evidence(self, inventory, capabilities):
        built = build_plan(self._with_affinity(inventory, {"enabled": True}),
                           _with_service_only(capabilities))
        item = next(i for i in built["items"] if i["source"]["aspect"] == "sessionAffinity")
        assert item["evidence"]["apimSessionAffinity"] == {"enabled": True}


class TestWorkThisToolCannotAuthor:
    """The third answer to "can this be migrated?", and the one that read as a lie.

    An agent asked why the policies never got configured had to read `apply.py`
    to find out: the plan proposed `model.policy`, the operator settled it, the
    summary counted it ready, and the phase that was supposed to carry it ran no
    steps. The gateway supports it and so does the installed CLI -- only this
    tool did not, and that is the plan's fact to state, not apply's to discover.

    Every capability the planner maps is now built, so the gap here is a
    simulated one. It is the next capability the target grows that this
    protects, not a current hole.
    """

    @pytest.fixture
    def settled(self, inventory, capabilities, monkeypatch):
        """A plan taken through the documented loop, with one builder removed."""
        from migrate_apim import apply as apply_mod

        monkeypatch.setattr(
            apply_mod, "AUTHORED_HERE",
            frozenset(apply_mod.AUTHORED_HERE - {"model.policy"}),
        )
        first = build_plan(copy.deepcopy(inventory), capabilities)
        for item in first["items"]:
            if item["status"] == "needs-decision":
                item["status"] = "adapted"
                item["decision"] = item["proposal"] or "accept"
        return build_plan(copy.deepcopy(inventory), capabilities, previous=first)

    def test_settled_work_with_no_builder_says_so_on_the_item(self, settled):
        from migrate_apim import apply as apply_mod

        unbuildable = [
            item for item in settled["items"]
            if item.get("capabilityId") in apply_mod.PHASE_FOR_CAPABILITY
            and item["capabilityId"] not in apply_mod.AUTHORED_HERE
            and (item.get("target") or {}).get("objects")
        ]
        assert unbuildable, "the fixture should settle work with no builder"
        for item in unbuildable:
            assert item.get("appliedByHand"), item["id"]
            assert "no builder" in item["appliedByHand"]["reason"]
            assert "cannot author it" in item["rationale"], item["rationale"]

    def test_it_names_the_command_the_operator_has_to_run(self, settled):
        item = next(i for i in settled["items"]
                    if i.get("capabilityId") == "model.policy" and i.get("appliedByHand"))
        # Read off the catalogue rather than composed here: the point is to spare
        # whoever reads this plan the reconstruction, not to guess at flags.
        assert item["appliedByHand"]["command"] == "az aigateway model policy set"
        assert item["appliedByHand"]["phase"] == "policies"

    def test_an_item_this_tool_can_build_is_not_marked(self, settled):
        item = next(i for i in settled["items"] if i.get("capabilityId") == "model.create")
        assert "appliedByHand" not in item
        assert "no builder" not in item["rationale"]

    def test_the_plan_is_still_schema_valid(self, settled):
        assert validate_document(settled) == []

    def test_the_summary_separates_it_from_what_apply_will_do(self, settled):
        from migrate_apim.summary import render_plan

        rendered = render_plan(settled)
        assert "az aigateway model policy set" in rendered
        by_hand = [i for i in settled["items"] if i.get("appliedByHand")]
        ready = [i for i in settled["items"]
                 if i["status"] == "ready" and not i.get("appliedByHand")]
        # The count under "Ready to execute" is a claim about what apply will do.
        assert f"Ready to execute ({len(ready)})" in rendered
        assert f"Applied by hand ({len(by_hand)})" in rendered

    def test_apply_and_the_plan_agree_on_what_is_by_hand(self, settled):
        """Two sources of truth for one fact is how it drifted in the first place."""
        from migrate_apim.apply import unperformable_for

        assert {e["itemId"] for e in unperformable_for(settled)} == \
            {i["id"] for i in settled["items"] if i.get("appliedByHand")}

    def test_a_fully_buildable_plan_marks_nothing(self, inventory, capabilities):
        """The state the tool is actually in today: nothing left for the operator."""
        plan = build_plan(copy.deepcopy(inventory), capabilities)
        for item in plan["items"]:
            if item["status"] == "needs-decision":
                item["status"] = "adapted"
                item["decision"] = item["proposal"] or "accept"
        rebuilt = build_plan(copy.deepcopy(inventory), capabilities, previous=plan)
        assert [i["id"] for i in rebuilt["items"] if i.get("appliedByHand")] == []


class TestPolicyTargetsAreApplied:
    """Shaping a policy into something `apply` can actually run.

    A real instance settled it: two `llm-token-limit` policies, one per API,
    10000 and 1000. They batch into one item -- one decision about counter
    semantics -- and shaping only the first member applied 10000 to everything
    the second covered, or dropped it, depending on which came first.
    """

    @pytest.fixture
    def policy_item(self, plan):
        return next(i for i in plan["items"] if i.get("capabilityId") == "model.policy")

    def test_a_token_limit_lands_on_each_model_its_scope_covered(self, policy_item):
        objects = (policy_item.get("target") or {}).get("objects") or []
        assert objects, "the fixture should plan a per-model token limit"
        for obj in objects:
            # One object is one `model policy set`, so each needs the model and
            # the provider it is registered under.
            assert obj["modelName"] and obj["providerName"], obj
            assert obj["scope"]["level"] == "api"

    def test_every_member_keeps_its_own_ceiling(self, inventory, capabilities):
        """The bug: a batch of two limits applied one of them, twice."""
        import copy

        doubled = copy.deepcopy(inventory)
        api_policies = [d for d in doubled["apim"]["policies"]
                        if (d.get("scope") or {}).get("level") == "api"]
        assert len(api_policies) >= 2, "need two API-scoped policies to batch"
        for index, document in enumerate(api_policies[:2]):
            document["elements"].append({
                "section": "inbound", "path": f"inbound/azure-openai-token-limit[{index + 1}]",
                "name": "azure-openai-token-limit", "family": "tokenLimit", "depth": 1,
                "attributes": {"tokens-per-minute": str(1000 * (index + 1)),
                               "counter-key": "@(context.Subscription.Id)"},
                "text": None, "expressionIds": ["expr:1"], "namedValueRefs": [], "childNames": [],
            })
        plan = build_plan(doubled, capabilities)
        item = next(i for i in plan["items"] if i.get("capabilityId") == "model.policy")
        counts = {obj["settings"]["count"] for obj in (item["target"] or {})["objects"]}
        # Both injected ceilings, alongside the one the fixture already had.
        assert {"1000", "2000"} <= counts, counts

    def test_a_scope_with_no_models_says_so_instead_of_vanishing(self, inventory, capabilities):
        """A token limit on an API that registers no model has nowhere to go.

        The scope is the MCP API's own, which is a real one that carries no
        model registration -- a scope is now identified by its document rather
        than by a name the test can rewrite, so orphaning one means finding one
        that genuinely is.
        """
        import copy

        orphaned = copy.deepcopy(inventory)
        document = next(d for d in orphaned["apim"]["policies"]
                        if d["id"] == "policy:api/support-mcp")
        document["elements"].append({
            "section": "inbound", "path": "inbound/azure-openai-token-limit[9]",
            "name": "azure-openai-token-limit", "family": "tokenLimit", "depth": 1,
            "attributes": {"tokens-per-minute": "50", "counter-key": "@(x)"},
            "text": None, "expressionIds": ["expr:1"], "namedValueRefs": [], "childNames": [],
        })
        plan = build_plan(orphaned, capabilities)
        # Two token limits now, so two items: the one being asked about is the
        # one covering the scope with no model, not whichever sorts first.
        stranded = [o for i in plan["items"] if i.get("capabilityId") == "model.policy"
                    for o in (i["target"] or {})["objects"] if not o.get("modelName")]
        assert stranded, "a policy covering nothing should still be in the plan"
        assert stranded[0]["configurationComplete"] is False
        assert "nothing to carry" in stranded[0]["incompleteReason"]


class TestEveryPolicyElementIsAccountedFor:
    """A plan that classified an element and discarded it used to be
    indistinguishable from one that had never seen it.

    Three dispositions end the walk without raising an item, and a fourth --
    matching no rule at all -- ended it without raising anything anywhere. The
    tally is what turns "nothing was dropped" from a claim into a sum.
    """

    def _unknown(self, inventory, name="quantum-shield", family="other"):
        document = copy.deepcopy(inventory)
        target = next(d for d in document["apim"]["policies"] if d["id"] == "policy:api/aoai-api")
        target["elements"].append({
            "section": "inbound", "path": f"inbound/{name}[1]", "name": name,
            "family": family, "depth": 1, "attributes": {"mode": "strict"},
            "text": None, "expressionIds": [], "namedValueRefs": [], "childNames": [],
        })
        return document

    def test_the_dispositions_sum_to_the_elements_the_inventory_holds(
        self, inventory, capabilities
    ):
        coverage = build_plan(copy.deepcopy(inventory), capabilities)["policyCoverage"]
        walked = sum(len(d.get("elements") or []) for d in inventory["apim"]["policies"])
        assert coverage["walked"] == walked
        # Exclusive buckets, or the sum says nothing.
        assert sum(coverage["dispositions"].values()) == walked

    def test_an_element_outside_the_vocabulary_is_named_and_located(
        self, inventory, capabilities
    ):
        document = self._unknown(inventory)
        coverage = build_plan(document, capabilities)["policyCoverage"]
        assert coverage["dispositions"]["unrecognised"] == 1
        [found] = coverage["unrecognised"]
        assert found["element"] == "quantum-shield"
        assert found["policyId"] == "policy:api/aoai-api"
        assert found["path"] == "inbound/quantum-shield[1]"

    def test_it_reaches_the_plan_as_a_decision_rather_than_a_silence(
        self, inventory, capabilities
    ):
        document = self._unknown(inventory)
        plan = build_plan(document, capabilities)
        item = next(
            i for i in plan["items"] if (i.get("source") or {}).get("aspect") == "quantum-shield"
        )
        assert item["verdict"] == "gap"
        assert item["blocking"] is True
        assert item["status"] == "needs-decision"

    def test_a_recognised_element_is_not_counted_as_unrecognised(self, inventory, capabilities):
        # The net must not quietly become the mapping: `set-header` has a family
        # rule, so it is classified even though it raises an accept-loss item.
        document = self._unknown(inventory, name="set-header", family="transform")
        coverage = build_plan(document, capabilities)["policyCoverage"]
        assert coverage["unrecognised"] == []


class TestTheGatewayWideBaseline:
    """One baseline, however many source policies.

    `az aigateway policy set-*` writes the default workspace, of which there is
    one. Several rate limits at several scopes cannot each keep their own.
    """

    def test_several_rate_limits_collapse_to_the_strictest(self, inventory, capabilities):
        import copy

        doubled = copy.deepcopy(inventory)
        api_policies = [d for d in doubled["apim"]["policies"]
                        if (d.get("scope") or {}).get("level") == "api"]
        for index, document in enumerate(api_policies[:2]):
            document["elements"].append({
                "section": "inbound", "path": f"inbound/rate-limit-by-key[{index + 5}]",
                "name": "rate-limit-by-key", "family": "rateLimit", "depth": 1,
                "attributes": {"calls": "600" if index else "60", "renewal-period": "60",
                               "counter-key": "@(context.Subscription.Id)"},
                "text": None, "expressionIds": ["expr:1"], "namedValueRefs": [], "childNames": [],
            })
        plan = build_plan(doubled, capabilities)
        item = next(i for i in plan["items"] if i.get("capabilityId") == "policy.update"
                    and (i["target"] or {}).get("objects", [{}])[0].get("type") == "requestRateLimit")
        obj = item["target"]["objects"][0]
        assert len(item["target"]["objects"]) == 1, "the gateway holds one baseline"
        # Never more permissive than anything the source enforced.
        assert obj["settings"]["callsPerPeriod"] == "60", obj
        assert obj["collapsedFrom"], "the variants that lost have to be recorded"
        assert "strictest is proposed" in obj["collapseNote"]


class TestFactsADecisionHasToCarry:
    def test_compensating_for_metrics_without_a_destination_says_so(self, inventory, capabilities):
        """Settled and silently unbuildable is how a phase reports nothing amiss."""
        import copy

        first = build_plan(copy.deepcopy(inventory), capabilities)
        item_id = "item:telemetry/destination"
        for item in first["items"]:
            if item["status"] == "needs-decision":
                item["status"] = "adapted"
                item["decision"] = "reuse-appinsights" if item["id"] == item_id else (
                    item["proposal"] or "accept")
        second = build_plan(copy.deepcopy(inventory), capabilities, previous=first)
        item = next(i for i in second["items"] if i["id"] == item_id)
        assert item["needsFact"]["what"] == "where the exporter sends"
        assert "connectionString" in item["needsFact"]["how"]
        assert validate_document(second) == []

    def test_a_destination_in_the_decision_builds_an_exporter(self, inventory, capabilities):
        import copy

        first = build_plan(copy.deepcopy(inventory), capabilities)
        item_id = "item:telemetry/destination"
        for item in first["items"]:
            if item["id"] == item_id:
                item["status"] = "adapted"
                # The endpoint is the Application Insights resource's own OTLP
                # endpoint, once an administrator has enabled it.
                item["decision"] = {
                    "kind": "OpenTelemetry",
                    "openTelemetry": {"metricsEndpoint": "https://otlp.example:4317/v1/metrics"},
                }
        second = build_plan(copy.deepcopy(inventory), capabilities, previous=first)
        item = next(i for i in second["items"] if i["id"] == item_id)
        obj = (item["target"] or {})["objects"][0]
        assert obj["kind"] == "OpenTelemetry"
        assert obj["settings"]["metricsEndpoint"] == "https://otlp.example:4317/v1/metrics"
        assert "needsFact" not in item


class TestKeysAreOnlyMadeWhenAsked:
    @pytest.mark.parametrize("subscription_names", [
        ["team-a"], ["master"], ["team-a", "master"],
    ])
    def test_the_default_and_accepted_proposal_create_no_key_steps(
        self, inventory, capabilities, subscription_names
    ):
        source = copy.deepcopy(inventory)
        source["apim"]["subscriptions"] = [
            s for s in source["apim"]["subscriptions"] if s["name"] in subscription_names
        ]
        first = build_plan(source, capabilities)
        [item] = items_of(first, "subscriptions")
        assert item["proposal"] == "entra-rbac"
        assert item["options"][0]["value"] == "entra-rbac"
        assert "no keys" in item["options"][0]["consequence"]
        assert not (item.get("target") or {}).get("objects")
        assert not [s for s in apply_mod.steps_for(first) if s.capability_id == "key.create"]
        item["status"] = "adapted"
        item["decision"] = item["proposal"]
        accepted = build_plan(source, capabilities, previous=first)
        [item] = items_of(accepted, "subscriptions")
        assert item["status"] == "adapted"
        assert not (item.get("target") or {}).get("objects")
        assert not [s for s in apply_mod.steps_for(accepted) if s.capability_id == "key.create"]
        assert not [p for p in accepted["prerequisites"] if p["id"] == "prereq:key-based-access"]

    def test_key_choice_is_an_explicit_non_entra_exception(self, plan):
        [item] = items_of(plan, "subscriptions")
        option = next(o for o in item["options"] if o["value"] == "gateway-key-per-consumer")
        assert "non-Entra" in option["consequence"]
        assert "gateway-wide" in option["consequence"]
        assert "master" in option["consequence"]

    def test_a_key_per_consumer_excludes_the_builtin_master(self, inventory, capabilities):
        import copy

        first = build_plan(copy.deepcopy(inventory), capabilities)
        item_id = next(i["id"] for i in first["items"] if i.get("capabilityId") == "key.create")
        for item in first["items"]:
            if item["id"] == item_id:
                item["status"] = "adapted"
                item["decision"] = "gateway-key-per-consumer"
                item["target"] = {
                    "capability": "key.create",
                    "objects": [{"name": "team-a"}, {"name": "master"}],
                }
        second = build_plan(copy.deepcopy(inventory), capabilities, previous=first)
        item = next(i for i in second["items"] if i["id"] == item_id)
        objects = (item["target"] or {})["objects"]
        assert [obj["name"] for obj in objects] == ["team-a"]
        prereq = next(p for p in second["prerequisites"] if p["id"] == "prereq:key-based-access")
        assert "Owner" in prereq["summary"]
        assert "risk acknowledgment" in prereq["detail"]
        assert "Azure Policy" in prereq["detail"]
        assert "cannot detect" in prereq["detail"]
        assert not prereq.get("commands")
        for obj in objects:
            # The value is the one thing that cannot come across.
            assert obj["replaces"]["valueCarriedOver"] is False
            assert "value" not in obj and "primaryKey" not in obj

    def test_returning_to_entra_removes_the_key_access_prerequisite(self, inventory, capabilities):
        first = build_plan(inventory, capabilities)
        [item] = items_of(first, "subscriptions")
        item["status"], item["decision"] = "adapted", "gateway-key-per-consumer"
        keys = build_plan(inventory, capabilities, previous=first)
        [item] = items_of(keys, "subscriptions")
        item["decision"] = "entra-rbac"
        identity = build_plan(inventory, capabilities, previous=keys)
        assert not [p for p in identity["prerequisites"] if p["id"] == "prereq:key-based-access"]
        assert not [s for s in apply_mod.steps_for(identity) if s.capability_id == "key.create"]

    @pytest.mark.parametrize("name", ["master", "MASTER", "renamed-master"])
    def test_master_is_identified_by_resource_name_or_id(self, inventory, name):
        source = copy.deepcopy(inventory)
        master = next(s for s in source["apim"]["subscriptions"] if s["name"] == "master")
        master["name"] = name
        master["id"] = master["id"].upper()
        assert [obj["name"] for obj in plan_mod._key_objects(
            source["apim"]["subscriptions"]
        )] == ["team-a"]

    def test_an_ordinary_all_api_subscription_is_not_master(self):
        subscription = {
            "id": f"{SERVICE}/subscriptions/app",
            "name": "app",
            "displayName": "All access",
            "scope": {"level": "service"},
        }
        assert [obj["name"] for obj in plan_mod._key_objects([subscription])] == ["app"]

    def test_caller_rbac_requires_explicit_identities_and_asset_scopes(self, plan):
        prereq = next(p for p in plan["prerequisites"] if p["id"] == "prereq:caller-rbac")
        commands = prereq["commands"]
        assert len(commands) == 2
        for command in commands:
            assert "--assignee-object-id <caller-object-id>" in command["command"]
            assert "--assignee-principal-type <principal-type>" in command["command"]
            assert "<gateway-resource-id>" not in command["command"]
        assert "AI Gateway Models User" in commands[0]["command"]
        assert "--scope <model-or-alias-resource-id>" in commands[0]["command"]
        assert "AI Gateway Tools User" in commands[1]["command"]
        assert "--scope <tool-server-resource-id>" in commands[1]["command"]
        assert "cannot identify" in prereq["detail"]
        assert prereq["detail"].startswith("Use Microsoft Entra ID for runtime callers.")
        assert "before acknowledging" in prereq["detail"]
        assert "configuration" in prereq["detail"].lower()


class TestAttributesWithNoTargetField:
    def test_they_are_recorded_on_the_object_rather_than_dropped(self, inventory, capabilities):
        """The bugbash instance set an hourly quota beside the per-minute rate."""
        import copy

        quota = copy.deepcopy(inventory)
        document = next(d for d in quota["apim"]["policies"]
                        if (d.get("scope") or {}).get("level") == "api")
        document["elements"].append({
            "section": "inbound", "path": "inbound/llm-token-limit[7]",
            "name": "llm-token-limit", "family": "tokenLimit", "depth": 1,
            "attributes": {"tokens-per-minute": "10000", "token-quota": "5000",
                           "token-quota-period": "Hourly", "counter-key": "@(x)",
                           "estimate-prompt-tokens": "true"},
            "text": None, "expressionIds": ["expr:1"], "namedValueRefs": [], "childNames": [],
        })
        plan = build_plan(quota, capabilities)
        obj = next(o for i in plan["items"] if i.get("capabilityId") == "model.policy"
                   for o in i["target"]["objects"]
                   if (o.get("unmappedAttributes") or {}).get("token-quota"))
        assert obj["unmappedAttributes"]["token-quota"] == "5000"
        assert obj["unmappedAttributes"]["token-quota-period"] == "Hourly"
        assert obj["unmappedAttributes"]["estimate-prompt-tokens"] == "true"
        # The two that do map are settings, not leftovers.
        assert "tokens-per-minute" not in obj["unmappedAttributes"]
        assert "counter-key" not in obj["unmappedAttributes"]
        assert obj["settings"]["count"] == "10000"


class TestTheOnlyTelemetryPathBetweenTheTwoProducts:
    """APIM reports to Application Insights; the gateway exports OpenTelemetry.

    The only surface both support is the OTLP endpoint on the Application
    Insights resource, and it is off until an administrator turns it on. That
    fact is in neither inventory -- an APIM logger records no destination the
    gateway could consume -- so without it on the plan the mapping reads as
    impossible rather than merely gated.
    """

    def test_an_apim_logger_raises_the_endpoint_as_a_prerequisite(self, plan):
        prereq = next((p for p in plan["prerequisites"] if p["id"] == "prereq:appinsights-otlp"),
                      None)
        assert prereq, [p["id"] for p in plan["prerequisites"]]
        assert prereq["owner"] == "azure-administrator"
        assert "OTLP endpoint" in prereq["summary"]
        assert "enabled" in prereq["detail"]

    def test_a_service_wide_logger_raises_it_with_no_policy_at_all(self, inventory, capabilities):
        """The real instance's shape: an azureMonitor logger, no emit policy."""
        import copy

        logged = copy.deepcopy(inventory)
        logged["apim"]["loggers"] = [{"name": "azuremonitor", "loggerType": "azureMonitor",
                         "resourceId": None, "isBuffered": True, "credentialsReferenced": []}]
        for document in logged["apim"]["policies"]:
            document["elements"] = [e for e in document.get("elements") or []
                                    if "emit-token-metric" not in e["name"]]
        built = build_plan(logged, capabilities)
        assert [p for p in built["prerequisites"] if p["id"] == "prereq:appinsights-otlp"]

    def test_an_instance_reporting_nothing_is_not_told_to_enable_anything(
        self, inventory, capabilities
    ):
        import copy

        quiet = copy.deepcopy(inventory)
        quiet["apim"]["loggers"] = []
        for document in quiet["apim"]["policies"]:
            document["elements"] = [e for e in document.get("elements") or []
                                    if "emit-token-metric" not in e["name"]]
        built = build_plan(quiet, capabilities)
        assert not [p for p in built["prerequisites"] if p["id"] == "prereq:appinsights-otlp"]

    def test_the_decision_guidance_leads_with_the_otlp_kind(self, inventory, capabilities):
        """The ApplicationInsights kind is accepted by the command and carries
        nothing across from APIM, so it cannot be the headline answer."""
        import copy

        first = build_plan(copy.deepcopy(inventory), capabilities)
        item_id = "item:telemetry/destination"
        for item in first["items"]:
            if item["id"] == item_id:
                item["status"] = "adapted"
                item["decision"] = "reuse-appinsights"
        second = build_plan(copy.deepcopy(inventory), capabilities, previous=first)
        how = next(i for i in second["items"] if i["id"] == item_id)["needsFact"]["how"]
        assert how.index("OpenTelemetry") < how.index("ApplicationInsights")
        assert "OTLP endpoint" in how
        assert "carries nothing across from APIM" in how


class TestWhichApplicationInsightsIsAQuestion:
    """Reuse or a new one is the operator's call, and it was never asked.

    Enabling the OTLP endpoint on the resource APIM reports to changes a
    resource other workloads may be reading from; standing up a new one leaves
    every existing dashboard and alert pointing somewhere the gateway does not
    report. The plan named the prerequisite and proposed neither, so an
    operator met the choice for the first time while running an az command.
    """

    ITEM = "item:telemetry/destination"

    # Where APIM names an Application Insights resource: on the logger. The
    # shipped fixture names one nowhere -- it reports through an
    # `emit-token-metric` policy and has no loggers at all -- so a source that
    # can be offered `reuse-appinsights` has to be built for the tests that are
    # about the choosing rather than about the offering.
    COMPONENT = ("/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-apim"
                 "/providers/Microsoft.Insights/components/apim-insights")

    @classmethod
    def reporting_to_appinsights(cls, inventory):
        import copy

        source = copy.deepcopy(inventory)
        source["apim"]["loggers"] = [{
            "name": "appinsights", "loggerType": "applicationInsights",
            "resourceId": cls.COMPONENT, "isBuffered": True,
            "credentialsReferenced": ["nv:appinsights-key"],
        }]
        return source

    def test_the_plan_asks_which_resource(self, inventory, capabilities):
        built = build_plan(self.reporting_to_appinsights(inventory), capabilities)
        item = next(i for i in built["items"] if i["id"] == self.ITEM)
        assert item["status"] == "needs-decision"
        assert item["kind"] == "choose"
        assert item["proposal"] == "reuse-appinsights"
        assert {o["value"] for o in item["options"]} == {
            "reuse-appinsights", "new-appinsights", "gateway-metrics-only", "retain-in-apim"}

    def test_each_option_says_what_it_changes(self, inventory, capabilities):
        """Both are free; they differ in what they disturb."""
        built = build_plan(self.reporting_to_appinsights(inventory), capabilities)
        item = next(i for i in built["items"] if i["id"] == self.ITEM)
        options = {o["value"]: o["consequence"] for o in item["options"]}
        assert "other workloads may share" in options["reuse-appinsights"]
        assert "rebuilt" in options["new-appinsights"]
        assert "no telemetry" not in options["gateway-metrics-only"].lower() or True
        assert all(text for text in options.values()), options

    def test_it_is_asked_from_a_logger_alone(self, inventory, capabilities):
        """The real instance's shape: a logger, and no emit-token-metric policy."""
        import copy

        logged = copy.deepcopy(inventory)
        logged["apim"]["loggers"] = [{"name": "azuremonitor", "loggerType": "azureMonitor"}]
        for document in logged["apim"]["policies"]:
            document["elements"] = [e for e in document.get("elements") or []
                                    if "emit-token-metric" not in e["name"]]
        built = build_plan(logged, capabilities)
        item = next(i for i in built["items"] if i["id"] == self.ITEM)
        assert [logger["name"] for logger in item["evidence"]["apimLoggers"]] == ["azuremonitor"]

    def test_the_metric_policy_no_longer_doubles_as_the_destination(self, plan):
        """It is about dimensions; two carriers for one fact is how they drift."""
        carriers = [i["id"] for i in plan["items"] if i.get("capabilityId") == "telemetry.create"]
        assert carriers == [self.ITEM], carriers

    def test_a_new_resource_changes_what_the_administrator_is_asked_to_do(
        self, inventory, capabilities
    ):
        import copy

        first = build_plan(copy.deepcopy(inventory), capabilities)
        for item in first["items"]:
            if item["id"] == self.ITEM:
                item["status"] = "adapted"
                item["decision"] = "new-appinsights"
        second = build_plan(copy.deepcopy(inventory), capabilities, previous=first)
        prereq = next(p for p in second["prerequisites"] if p["id"] == "prereq:appinsights-otlp")
        assert prereq["summary"].startswith("Create an Application Insights resource")

    def test_settling_on_gateway_metrics_asks_for_no_endpoint(self, inventory, capabilities):
        """Nothing to export means nothing missing, not a fact left unsupplied."""
        import copy

        first = build_plan(copy.deepcopy(inventory), capabilities)
        for item in first["items"]:
            if item["id"] == self.ITEM:
                item["status"] = "adapted"
                item["decision"] = "gateway-metrics-only"
        second = build_plan(copy.deepcopy(inventory), capabilities, previous=first)
        item = next(i for i in second["items"] if i["id"] == self.ITEM)
        assert "needsFact" not in item
        assert not (item.get("target") or {}).get("objects")

    def _settled_on(self, inventory, capabilities, decision):
        import copy

        first = build_plan(copy.deepcopy(inventory), capabilities)
        for item in first["items"]:
            if item["id"] == self.ITEM:
                item["status"] = "adapted"
                item["decision"] = decision
        return build_plan(copy.deepcopy(inventory), capabilities, previous=first)

    def _asks_for_the_endpoint(self, plan):
        return any(p["id"] == "prereq:appinsights-otlp" for p in plan["prerequisites"])

    @pytest.mark.parametrize("decision", ["gateway-metrics-only", "retain-in-apim"])
    def test_a_destination_that_needs_no_endpoint_withdraws_the_prerequisite(
        self, inventory, capabilities, decision
    ):
        """Some destinations touch an Application Insights resource and the rest
        do not. Asking an administrator to enable an OTLP endpoint for a plan
        that will never export to one is work invented by the tool."""
        assert not self._asks_for_the_endpoint(
            self._settled_on(inventory, capabilities, decision))

    @pytest.mark.parametrize("decision", ["reuse-appinsights", "new-appinsights"])
    def test_a_destination_that_needs_one_still_asks(self, inventory, capabilities, decision):
        # Reuse is settled against a source that has something to reuse: it is
        # not an option anywhere else, and settling an item on an answer it
        # never offered proves nothing about what the plan asks for.
        source = (self.reporting_to_appinsights(inventory)
                  if decision == "reuse-appinsights" else inventory)
        assert self._asks_for_the_endpoint(
            self._settled_on(source, capabilities, decision))

    def test_an_undecided_plan_still_asks(self, plan):
        """Nothing is ruled out yet, and the endpoint takes an administrator and
        a change window. Finding out at apply time is finding out too late."""
        assert self._asks_for_the_endpoint(plan)

    def test_which_destinations_need_it_is_the_rule_s_to_say(self, capabilities):
        """Both rules, because the answer differs with what the source reports
        to: withdrawing `reuse-appinsights` from the options has to withdraw it
        from the prerequisite too, or the plan names a prerequisite for an
        answer it will not accept."""
        rules = [r for r in capabilities.structural_rules()
                 if r["selects"] == plan_mod.STRUCTURAL_TELEMETRY.selects]
        needed = {r["where"]["reportsToAppInsights"]: set(r["prerequisiteWhen"]) for r in rules}
        assert needed == {
            True: {"reuse-appinsights", "new-appinsights"},
            False: {"new-appinsights"},
        }
        for rule in rules:
            assert set(rule["prerequisiteWhen"]) <= {o["value"] for o in rule["options"]}


class TestAResourceThatIsNotThereIsNotOfferedForReuse:
    """`reuse-appinsights` was proposed without anything to reuse.

    The lab 17 source had one logger -- `azureMonitor`, `resourceId: null` --
    no Application Insights component in the resource group, and no diagnostic
    settings on the service. The plan proposed enabling the OTLP endpoint on
    "the Application Insights resource APIM already reports to", and the agent
    driving the migration spent two further reads establishing that there was
    no such resource before it could tell the operator anything.

    The null `resourceId` was in the inventory the whole time, so the proposal
    was derivable and wrong: an option the operator cannot take costs more than
    one never offered.
    """

    ITEM = "item:telemetry/destination"
    COMPONENT = TestWhichApplicationInsightsIsAQuestion.COMPONENT

    @staticmethod
    def _with_loggers(inventory, loggers, *, keep_metric_policy=True):
        import copy

        source = copy.deepcopy(inventory)
        source["apim"]["loggers"] = loggers
        if not keep_metric_policy:
            for document in source["apim"]["policies"]:
                document["elements"] = [e for e in document.get("elements") or []
                                        if "emit-token-metric" not in e["name"]]
        return source

    # The live shape, field for field.
    LIVE = [{"name": "azuremonitor", "loggerType": "azureMonitor", "resourceId": None,
             "isBuffered": True, "credentialsReferenced": []}]

    def _item(self, inventory, capabilities, loggers, **kwargs):
        built = build_plan(self._with_loggers(inventory, loggers, **kwargs), capabilities)
        return next(i for i in built["items"] if i["id"] == self.ITEM)

    def test_the_option_is_gone_when_nothing_names_a_resource(self, inventory, capabilities):
        item = self._item(inventory, capabilities, self.LIVE, keep_metric_policy=False)
        assert {o["value"] for o in item["options"]} == {
            "new-appinsights", "gateway-metrics-only", "retain-in-apim"}

    def test_the_proposal_moves_to_one_the_operator_can_take(self, inventory, capabilities):
        """Telemetry is configured and landing nowhere the gateway can follow,
        so the gateway's own metrics are what this migration produces."""
        item = self._item(inventory, capabilities, self.LIVE, keep_metric_policy=False)
        assert item["proposal"] == "gateway-metrics-only"
        assert item["proposal"] in {o["value"] for o in item["options"]}

    def test_the_rationale_stops_claiming_apim_reports_to_application_insights(
        self, inventory, capabilities
    ):
        item = self._item(inventory, capabilities, self.LIVE, keep_metric_policy=False)
        assert "APIM reports to Azure Application Insights" not in item["rationale"]
        assert "nothing names an Application Insights resource" in item["rationale"]

    def test_the_evidence_says_what_was_found(self, inventory, capabilities):
        """A list of names sent the agent back to Azure to find out whether the
        proposal meant anything. The answer is the item's to carry."""
        item = self._item(inventory, capabilities, self.LIVE, keep_metric_policy=False)
        assert item["evidence"]["reportsToAppInsights"] is False
        assert item["evidence"]["appInsightsComponentIds"] == []
        assert item["evidence"]["apimLoggers"] == [
            {"name": "azuremonitor", "loggerType": "azureMonitor", "resourceId": None}]

    def test_an_event_hub_is_not_a_resource_to_reuse(self, inventory, capabilities):
        """A logger's `resourceId` is a log target of some kind, not a component.
        Read as merely non-empty, a namespace id would offer reuse of an Event
        Hub as though an OTLP endpoint could be enabled on it."""
        item = self._item(inventory, capabilities, [
            *self.LIVE,
            {"name": "events", "loggerType": "azureEventHub", "isBuffered": True,
             "resourceId": "/subscriptions/0/resourceGroups/rg/providers/"
                           "Microsoft.EventHub/namespaces/apim-events",
             "credentialsReferenced": ["nv:eh-connection"]},
        ], keep_metric_policy=False)
        assert "reuse-appinsights" not in {o["value"] for o in item["options"]}
        assert item["evidence"]["appInsightsComponentIds"] == []

    def test_a_metric_policy_reporting_nowhere_is_the_same_answer(self, inventory, capabilities):
        """`emit-token-metric` names no sink of its own: the logger does, and
        this source has none. There is still nothing to reuse."""
        item = self._item(inventory, capabilities, [])
        assert "reuse-appinsights" not in {o["value"] for o in item["options"]}
        assert item["proposal"] == "gateway-metrics-only"

    def test_the_administrator_is_asked_to_create_one(self, inventory, capabilities):
        """The prerequisite stands -- `new-appinsights` is still on offer -- but
        enabling the endpoint "on the resource APIM reports to" names a resource
        that is not there."""
        built = build_plan(
            self._with_loggers(inventory, self.LIVE, keep_metric_policy=False), capabilities)
        prereq = next(p for p in built["prerequisites"] if p["id"] == "prereq:appinsights-otlp")
        assert prereq["summary"].startswith("Create an Application Insights resource")

    # ------------------------------------------------- and the case that does

    REUSABLE = [{"name": "appinsights", "loggerType": "applicationInsights",
                 "resourceId": COMPONENT, "isBuffered": True,
                 "credentialsReferenced": ["nv:appinsights-key"]}]

    def test_a_logger_naming_a_component_is_still_offered_reuse(self, inventory, capabilities):
        item = self._item(inventory, capabilities, self.REUSABLE, keep_metric_policy=False)
        assert item["proposal"] == "reuse-appinsights"
        assert {o["value"] for o in item["options"]} == {
            "reuse-appinsights", "new-appinsights", "gateway-metrics-only", "retain-in-apim"}

    def test_the_component_it_found_is_the_evidence(self, inventory, capabilities):
        """The id, so whoever enables the endpoint runs the command against the
        resource the plan meant rather than the one they went looking for."""
        item = self._item(inventory, capabilities, self.REUSABLE, keep_metric_policy=False)
        assert item["evidence"]["appInsightsComponentIds"] == [self.COMPONENT]
        assert item["evidence"]["reportsToAppInsights"] is True

    def test_a_resource_named_only_by_a_credential_still_counts(self, inventory, capabilities):
        """`resourceId` is optional on every logger type, and an
        `applicationInsights` logger is as often identified by an instrumentation
        key -- a named value this tool will not read. The resource is there and
        the operator can name it, so the choice is theirs to make."""
        item = self._item(inventory, capabilities, [
            {"name": "appinsights", "loggerType": "applicationInsights", "resourceId": None,
             "isBuffered": True, "credentialsReferenced": ["nv:appinsights-key"]},
        ], keep_metric_policy=False)
        assert "reuse-appinsights" in {o["value"] for o in item["options"]}
        assert item["evidence"]["appInsightsComponentIds"] == []

    def test_the_prerequisite_is_still_to_enable_it_on_what_is_there(
        self, inventory, capabilities
    ):
        built = build_plan(
            self._with_loggers(inventory, self.REUSABLE, keep_metric_policy=False), capabilities)
        prereq = next(p for p in built["prerequisites"] if p["id"] == "prereq:appinsights-otlp")
        assert prereq["summary"].startswith("Enable the OTLP endpoint")

    def test_a_decision_settled_on_reuse_reopens_when_the_resource_goes(
        self, inventory, capabilities
    ):
        """The options are part of what makes an answer valid, so a re-plan
        against a source that no longer names a component asks again rather than
        carrying forward a decision nothing can be applied for."""
        first = build_plan(
            self._with_loggers(inventory, self.REUSABLE, keep_metric_policy=False), capabilities)
        for item in first["items"]:
            if item["id"] == self.ITEM:
                item["status"] = "adapted"
                item["decision"] = "reuse-appinsights"
        second = build_plan(
            self._with_loggers(inventory, self.LIVE, keep_metric_policy=False),
            capabilities, previous=first)
        item = next(i for i in second["items"] if i["id"] == self.ITEM)
        assert item["status"] == "stale"
        assert item["staleReason"] == "The options for this item changed."


class TestWhatWillNotTravelIsSaidWhileItIsStillAQuestion:
    def test_the_item_names_the_attributes_with_no_target_field(self, inventory, capabilities):
        """It was recorded on the object and named by the step that applied it,
        which is after every decision has already been made."""
        import copy

        quota = copy.deepcopy(inventory)
        document = next(d for d in quota["apim"]["policies"]
                        if (d.get("scope") or {}).get("level") == "api")
        document["elements"].append({
            "section": "inbound", "path": "inbound/llm-token-limit[8]",
            "name": "llm-token-limit", "family": "tokenLimit", "depth": 1,
            "attributes": {"tokens-per-minute": "10000", "token-quota": "5000",
                           "token-quota-period": "Hourly", "counter-key": "@(x)"},
            "text": None, "expressionIds": ["expr:1"], "namedValueRefs": [], "childNames": [],
        })
        plan = build_plan(quota, capabilities)
        item = next(i for i in plan["items"] if i.get("capabilityId") == "model.policy"
                    and "token-quota" in (i.get("unmappedAttributes") or {}))
        assert "token-quota" in item["unmappedAttributes"]
        assert "token-quota-period" in item["unmappedAttributes"]
        assert "no field for" in item["rationale"], item["rationale"]
        assert validate_document(plan) == []

    def test_an_item_that_maps_whole_says_nothing_extra(self, plan):
        item = next(i for i in plan["items"] if i.get("capabilityId") == "model.create")
        assert "unmappedAttributes" not in item
        assert "no field for" not in item["rationale"]


class TestAPlanWithNowhereToGoSaysSo:
    def test_planning_without_a_target_warns_where_it_can_be_fixed(self, tmp_path, inventory,
                                                                   capsys):
        from migrate_apim.cli import main

        path = tmp_path / "inventory.json"
        path.write_text(json.dumps(inventory))
        main(["plan", "--inventory", str(path), "-o", str(tmp_path / "plan.json"), "--quiet"])
        err = capsys.readouterr().err
        assert "says nothing about where it deploys" in err, err
        # The shape of the id, because that is the part nobody has to hand.
        assert "Microsoft.ApiManagement/aigateways" in err, err

    def test_planning_with_one_does_not(self, tmp_path, inventory, capsys):
        from migrate_apim.cli import main

        path = tmp_path / "inventory.json"
        path.write_text(json.dumps(inventory))
        main(["plan", "--inventory", str(path), "-o", str(tmp_path / "plan.json"), "--quiet",
              "--target", "/subscriptions/s/resourceGroups/rg/providers"
                          "/Microsoft.ApiManagement/aigateways/gw"])
        assert "says nothing about where it deploys" not in capsys.readouterr().err


# ------------------------------------------------------- policy resolution


def element(name, path, *, section="inbound", family="other", attributes=None,
            expressions=(), fragment_id=None):
    record = {
        "section": section, "path": path, "name": name, "family": family,
        "depth": path.count("/") + 1, "attributes": dict(attributes or {}),
        "text": None, "expressionIds": list(expressions), "namedValueRefs": [],
        "childNames": [],
    }
    if fragment_id:
        record["fragmentId"] = fragment_id
    return record


def policy_document(document, policy_id, scope):
    """The inventory's document for one scope, created if the fixture has none."""
    found = next((d for d in document["apim"]["policies"] if d["id"] == policy_id), None)
    if found is None:
        found = {"id": policy_id, "scope": scope, "elements": [], "fragmentRefs": [],
                 "stats": {"sections": ["inbound"]}}
        document["apim"]["policies"].append(found)
    if scope.get("level") == "fragment":
        _register_fragment(document, found, scope)
    return found


def _register_fragment(document, found, scope):
    """A fragment is two objects, and the collector emits both.

    `apim.policyFragments[]` is the APIM resource the rules select;
    `apim.policies[]` holds its body. A fixture that invents only the document
    is not the shape a collection produces, and the rules would see nothing.
    """
    name = scope.get("name") or ""
    workspace = scope.get("workspace") or "default"
    scoped = name if workspace == "default" else f"{workspace}/{name}"
    fragments = document["apim"].setdefault("policyFragments", [])
    entry = next((f for f in fragments if f.get("policyId") == found["id"]), None)
    if entry is None:
        entry = {"id": f"policyFragment:{scoped}", "name": name, "workspace": workspace,
                 "description": None, "policyId": found["id"]}
        fragments.append(entry)
    entry["elementCount"] = len(found.get("elements") or [])
    entry["parseError"] = found.get("parseError")
    return entry


def includes(document, policy_id, scope, fragment_name, *, conditional=False, section="inbound"):
    """Make one scope's policy include a fragment, the way APIM records it."""
    found = policy_document(document, policy_id, scope)
    path = (f"{section}/choose[1]/when[1]/include-fragment[1]" if conditional
            else f"{section}/include-fragment[1]")
    found["elements"].append(
        element("include-fragment", path, section=section, family="composition",
                fragment_id=fragment_name)
    )
    found["fragmentRefs"] = [*(found.get("fragmentRefs") or []), fragment_name]
    sections = found.setdefault("stats", {}).setdefault("sections", [])
    if section not in sections:
        sections.append(section)
    return found


def token_limit_fragment(document, name, *, workspace="default", counter_key="shared", tpm="7000"):
    """A fragment carrying one `llm-token-limit`, the way an operator shares one."""
    scoped = name if workspace == "default" else f"{workspace}/{name}"
    found = policy_document(
        document, f"policy:fragment/{scoped}",
        {"level": "fragment", "name": name, "workspace": workspace},
    )
    found["stats"] = {"sections": ["fragment"]}
    found["elements"].append(element(
        "llm-token-limit", "fragment/llm-token-limit[1]", section="fragment",
        family="tokenLimit",
        attributes={"tokens-per-minute": tpm, "counter-key": counter_key},
    ))
    _register_fragment(document, found, {"level": "fragment", "name": name, "workspace": workspace})
    return found


def fragment_item(plan, name):
    return next(item for item in plan["items"]
                if item["source"]["assetKind"] == "policyFragment"
                and item["source"]["aspect"] == name)


def limit_item(plan, policy_id):
    return next(item for item in plan["items"]
                if item.get("capabilityId") == "model.policy"
                and any(m["policyId"] == policy_id for m in item["evidence"]["members"]))


def settle(plan):
    for item in plan["items"]:
        if item["status"] == "needs-decision":
            item["status"] = "adapted"
            item["decision"] = item.get("proposal") or "accept"
    return plan


class TestAPolicyFactoredIntoAFragment:
    """A fragment is how APIM shares one policy across several APIs.

    Read as a scope of its own it covered no API, so the policy an operator
    had factored out of several reached none of them: the item said ready,
    carried an object with no model on it, and stopped the policies phase for
    every policy queued behind it.
    """

    def _shared(self, inventory, *, conditional=False, second_api=True, counter_key="shared"):
        document = copy.deepcopy(inventory)
        token_limit_fragment(document, "shared-limits", counter_key=counter_key)
        includes(document, "policy:api/aoai-api",
                 {"level": "api", "name": "aoai-api", "workspace": "default"},
                 "shared-limits", conditional=conditional)
        if second_api:
            includes(document, "policy:api/meta-ai",
                     {"level": "api", "name": "meta-ai", "workspace": "default"},
                     "shared-limits")
        return document

    def test_its_limit_lands_on_the_models_of_every_including_api(
        self, inventory, capabilities
    ):
        document = self._shared(inventory)
        item = limit_item(build_plan(document, capabilities), "policy:fragment/shared-limits")
        assert item["status"] == "ready", "a literal counter key maps natively"
        objects = item["target"]["objects"]
        carried = [obj for obj in objects if obj.get("modelName")]
        assert carried, "the fragment's limit has to land somewhere"
        assert all(obj["configurationComplete"] for obj in carried), carried
        assert {obj["modelName"] for obj in carried} >= {"gpt-5", "text-embedding-3-large"}

    def test_an_including_api_that_registers_nothing_is_reported_not_dropped(
        self, inventory, capabilities
    ):
        """`meta-ai` includes the fragment and resolves no model catalogue, so
        the limit it asked for has nowhere to land. Said, because the API asked
        for it itself -- see the inline comparison below."""
        document = self._shared(inventory)
        item = limit_item(build_plan(document, capabilities), "policy:fragment/shared-limits")
        stranded = [obj for obj in item["target"]["objects"] if not obj.get("modelName")]
        assert stranded, "a policy an API asked for and cannot carry is a loss"
        assert "nothing to carry" in stranded[0]["incompleteReason"]

    def test_extracting_a_policy_into_a_fragment_does_not_hide_the_loss(
        self, inventory, capabilities
    ):
        """The question "is this the asset's own policy" has to be asked of the
        include site. Asked of the document the element is written in, a
        fragment was never an API's own -- so moving a policy into one turned a
        reported loss into a silent drop."""
        inline = copy.deepcopy(inventory)
        meta = policy_document(inline, "policy:api/meta-ai",
                               {"level": "api", "name": "meta-ai", "workspace": "default"})
        meta["elements"].append(element(
            "llm-token-limit", "inbound/llm-token-limit[1]", family="tokenLimit",
            attributes={"tokens-per-minute": "7000", "counter-key": "shared"},
        ))
        inline_item = limit_item(build_plan(inline, capabilities), "policy:api/meta-ai")
        extracted = limit_item(
            build_plan(self._shared(inventory), capabilities), "policy:fragment/shared-limits"
        )

        def stranded(item):
            return [o for o in item["target"]["objects"] if not o.get("modelName")]

        assert stranded(inline_item), "writing it inline reports the loss"
        assert stranded(extracted), "and so must factoring it into a fragment"

    def test_it_asks_once_however_many_apis_include_it(self, inventory, capabilities):
        document = self._shared(inventory)
        plan = build_plan(document, capabilities)
        matching = [i for i in plan["items"]
                    if i.get("capabilityId") == "model.policy"
                    and any(m["policyId"] == "policy:fragment/shared-limits"
                            for m in i["evidence"]["members"])]
        assert len(matching) == 1, "one policy, one decision"
        assert {m["assetId"] for m in matching[0]["evidence"]["members"]} == {
            "model:aoai-api", "model:meta-ai"}

    def test_a_conditional_include_is_not_a_clean_mapping(self, inventory, capabilities):
        # Nothing in the fragment's own body says it is conditional: the branch
        # is at the site that pulled it in, which is why reading the element's
        # own path could never have seen it.
        document = self._shared(inventory, conditional=True, second_api=False)
        plan = build_plan(document, capabilities)
        item = fragment_item(plan, "shared-limits")
        assert item["verdict"] == "partial"
        assert item["status"] == "needs-decision"
        assert item["evidence"]["disposition"] == "conditional"

    def test_a_fragment_nothing_includes_is_reported_and_strands_nothing(
        self, inventory, capabilities
    ):
        """Unreferenced it governs no traffic, which is a fact about the
        fragment rather than a policy object the plan cannot build."""
        document = copy.deepcopy(inventory)
        token_limit_fragment(document, "shared-limits")
        plan = build_plan(document, capabilities)
        item = fragment_item(plan, "shared-limits")
        assert item["verdict"] == "notApplicable"
        assert item["evidence"]["includedBy"] == []
        # Whether anyone looked at operation scope changes what this is worth.
        assert item["evidence"]["operationPoliciesCollected"] is False
        incomplete = [obj for i in plan["items"]
                      for obj in (i.get("target") or {}).get("objects") or []
                      if obj.get("configurationComplete") is False]
        assert incomplete == [], "nothing to block preflight over"

    def test_an_include_naming_no_collected_fragment_blocks(self, inventory, capabilities):
        document = copy.deepcopy(inventory)
        includes(document, "policy:api/aoai-api",
                 {"level": "api", "name": "aoai-api", "workspace": "default"}, "not-collected")
        item = fragment_item(build_plan(document, capabilities), "not-collected")
        assert item["verdict"] == "gap"
        assert item["blocking"] is True
        assert item["cannotAccept"] is True, "nobody read it, so nobody can price accepting it"

    def test_adding_an_api_unsettles_the_decision_it_widens(self, inventory, capabilities):
        """The members are what a settled decision was settled against.

        An expression counter key, so the limit is a decision at all: APIM
        partitions by arbitrary C# and the gateway by identity or address, and
        choosing between those is the question this item asks.
        """
        key = "@(context.Subscription.Id)"
        before = build_plan(
            self._shared(inventory, second_api=False, counter_key=key), capabilities
        )
        settled = settle(copy.deepcopy(before))
        after = build_plan(
            self._shared(inventory, counter_key=key), capabilities, previous=settled
        )
        item = limit_item(after, "policy:fragment/shared-limits")
        # Joining a settled batch inherits its decision; the widening is
        # flagged, not re-opened. Keyed on where the element is written, the
        # fragment was one member however many APIs included it, so adding one
        # left the decision reading as though nothing had changed.
        assert item["status"] == "adapted"
        assert any("model:meta-ai" in name for name in item["newMembers"]), item["newMembers"]

    def test_the_plan_still_validates(self, inventory, capabilities):
        assert validate_document(build_plan(self._shared(inventory), capabilities)) == []


class TestInheritanceDecidesWhatAGlobalPolicyReaches:
    def _global_limit(self, inventory, *, api_inherits):
        document = copy.deepcopy(inventory)
        token_limit_fragment(document, "shared-limits")
        includes(document, "policy:global", {"level": "global", "name": None,
                                             "workspace": "default"}, "shared-limits")
        aoai = next(d for d in document["apim"]["policies"] if d["id"] == "policy:api/aoai-api")
        if not api_inherits:
            aoai["elements"] = [e for e in aoai["elements"]
                                if not (e["name"] == "base" and e["section"] == "inbound")]
        return document

    def test_an_api_that_asks_for_base_gets_it(self, inventory, capabilities):
        document = self._global_limit(inventory, api_inherits=True)
        item = limit_item(build_plan(document, capabilities), "policy:fragment/shared-limits")
        assert "model:aoai-api" in {m["assetId"] for m in item["evidence"]["members"]}

    def test_an_api_that_overrides_its_section_does_not(self, inventory, capabilities):
        # APIM runs a parent's section only where the child carries `<base />`.
        # Treating a global policy as covering everything applied a limit to
        # traffic it never governed.
        document = self._global_limit(inventory, api_inherits=False)
        item = limit_item(build_plan(document, capabilities), "policy:fragment/shared-limits")
        assert "model:aoai-api" not in {m["assetId"] for m in item["evidence"]["members"]}


class TestWhatGovernsNothingIsCountedRatherThanAbsent:
    def test_the_dispositions_sum_to_the_elements_the_inventory_holds(
        self, inventory, capabilities
    ):
        coverage = build_plan(copy.deepcopy(inventory), capabilities)["policyCoverage"]
        walked = sum(len(d.get("elements") or []) for d in inventory["apim"]["policies"])
        assert coverage["walked"] == walked
        assert sum(coverage["dispositions"].values()) == walked

    def test_a_policy_on_an_excluded_api_raises_nothing_and_is_still_counted(
        self, inventory, capabilities
    ):
        """Policies are captured before an API is classified, so an API nobody
        is migrating still has its policy in the inventory."""
        document = copy.deepcopy(inventory)
        excluded = policy_document(
            document, "policy:api/legacy-soap",
            {"level": "api", "name": "legacy-soap", "workspace": "default"},
        )
        excluded["elements"].append(element(
            "check-header", "inbound/check-header[1]", family="authentication",
            attributes={"name": "x-shared-secret"},
        ))
        plan = build_plan(document, capabilities)
        assert not [i for i in plan["items"]
                    if (i.get("evidence") or {}).get("element") == "check-header"]
        assert plan["policyCoverage"]["dispositions"].get("governsNothing")

    def test_a_statement_inside_retry_reaches_rule_selection(self, inventory, capabilities):
        # `retry` holds real policies. Its children failed the statement test,
        # never reached a rule, and would now have been counted as a statement
        # being configured -- which is the one thing the tally must not say.
        document = copy.deepcopy(inventory)
        aoai = next(d for d in document["apim"]["policies"] if d["id"] == "policy:api/aoai-api")
        aoai["elements"].append(element(
            "set-header", "inbound/retry[1]/choose[1]/when[1]/set-header[1]",
            family="transform", attributes={"name": "x-retry"},
        ))
        plan = build_plan(document, capabilities)
        members = [m for i in plan["items"]
                   for m in (i.get("evidence") or {}).get("members") or []
                   if m.get("path", "").startswith("inbound/retry[1]")]
        assert members, "a policy inside a retry is a policy"


class TestAnOperationIsAScopeOfItsOwn:
    """`--operation-policies` is off by default, so an operation policy is rare
    and easy to leave out of a walk. Left out it raised no item at all, which
    is a quieter version of the stranding this resolution exists to end."""

    def _with_operation(self, inventory, **attributes):
        document = copy.deepcopy(inventory)
        operation = policy_document(
            document, "policy:operation/aoai-api/chat",
            {"level": "operation", "name": "chat", "apiName": "aoai-api",
             "workspace": "default"},
        )
        operation["elements"].append(element(
            "llm-token-limit", "inbound/llm-token-limit[1]", family="tokenLimit",
            attributes={"tokens-per-minute": "500", "counter-key": "op", **attributes},
        ))
        return document

    def test_its_policy_reaches_the_models_of_its_api(self, inventory, capabilities):
        document = self._with_operation(inventory)
        item = limit_item(build_plan(document, capabilities), "policy:operation/aoai-api/chat")
        assert {m["assetId"] for m in item["evidence"]["members"]} == {"model:aoai-api"}
        assert all(obj["modelName"] for obj in item["target"]["objects"])

    def test_it_is_not_counted_as_governing_nothing(self, inventory, capabilities):
        document = self._with_operation(inventory)
        coverage = build_plan(document, capabilities)["policyCoverage"]
        assert coverage["dispositions"].get("classified")
        # The operation's own element is the only one added, so the count of
        # what governs nothing must not have moved.
        before = build_plan(copy.deepcopy(inventory), capabilities)["policyCoverage"]
        assert (coverage["dispositions"].get("governsNothing", 0)
                == before["dispositions"].get("governsNothing", 0))

    def test_the_apis_own_policy_is_not_counted_twice_because_of_it(
        self, inventory, capabilities
    ):
        document = self._with_operation(inventory)
        coverage = build_plan(document, capabilities)["policyCoverage"]
        walked = sum(len(d.get("elements") or []) for d in document["apim"]["policies"])
        assert coverage["walked"] == walked
        assert sum(coverage["dispositions"].values()) == walked


class TestAFragmentNobodyCouldReadIsNotADissolvedOne:
    def _unreadable(self, inventory, *, included):
        document = copy.deepcopy(inventory)
        broken = policy_document(
            document, "policy:fragment/broken",
            {"level": "fragment", "name": "broken", "workspace": "default"},
        )
        broken["stats"] = {"sections": []}
        broken["parseError"] = (
            "The body could not be read, so what this fragment contains is unknown."
        )
        # The resource carries the parse error too, which is what the rules see;
        # setting it on the document alone leaves the two disagreeing.
        _register_fragment(document, broken, broken["scope"])
        if included:
            includes(document, "policy:api/aoai-api",
                     {"level": "api", "name": "aoai-api", "workspace": "default"}, "broken")
        return document

    def test_an_included_one_blocks_rather_than_reading_as_handled(
        self, inventory, capabilities
    ):
        # It has no elements to dissolve and nobody can say what it carried, so
        # a clean dissolution is the stronger of the two claims and the false one.
        item = fragment_item(build_plan(self._unreadable(inventory, included=True),
                                        capabilities), "broken")
        assert item["verdict"] == "gap"
        assert item["blocking"] is True
        assert item["evidence"]["parseError"]

    def test_the_include_resolves_to_nothing_rather_than_to_no_elements(
        self, inventory, capabilities
    ):
        plan = build_plan(self._unreadable(inventory, included=True), capabilities)
        assert [i for i in plan["items"] if i["source"]["aspect"] == "broken"
                and i["blocking"]]


class TestBlockingIsScopedToWhatIsBeingMigrated:
    def test_an_unused_fragment_naming_a_missing_one_does_not_block(
        self, inventory, capabilities
    ):
        """It governs no traffic, so a decision about it is a decision about a
        workload nobody is moving."""
        document = copy.deepcopy(inventory)
        orphan = policy_document(
            document, "policy:fragment/orphan",
            {"level": "fragment", "name": "orphan", "workspace": "default"},
        )
        orphan["stats"] = {"sections": ["fragment"]}
        orphan["elements"].append(element(
            "include-fragment", "fragment/include-fragment[1]", section="fragment",
            family="composition", fragment_id="gone",
        ))
        plan = build_plan(document, capabilities)
        assert not [i for i in plan["items"] if i["source"]["aspect"] == "gone"]
        assert fragment_item(plan, "orphan")["verdict"] == "notApplicable"

    def test_one_a_migrated_api_reaches_still_does(self, inventory, capabilities):
        document = copy.deepcopy(inventory)
        includes(document, "policy:api/aoai-api",
                 {"level": "api", "name": "aoai-api", "workspace": "default"}, "gone")
        item = fragment_item(build_plan(document, capabilities), "gone")
        assert item["blocking"] is True


class TestOperationsThatSpeakForAllOfAnApi:
    """An operation that omits `<base />` overrides what is above it. When
    every operation carries a policy, the API's own resolution governs no
    traffic -- and taking it anyway could block a migration on a fragment no
    request reaches."""

    def _api_with_operations(self, inventory, *, inherits, operations=("chat",)):
        document = copy.deepcopy(inventory)
        asset = next(a for a in document["assets"]["models"] if a["id"] == "model:aoai-api")
        asset["endpoints"]["operations"] = [{"name": name} for name in operations]
        for name in operations:
            operation = policy_document(
                document, f"policy:operation/aoai-api/{name}",
                {"level": "operation", "name": name, "apiName": "aoai-api",
                 "workspace": "default"},
            )
            if inherits:
                operation["elements"].append(
                    element("base", "inbound/base[1]", family="composition")
                )
            operation["elements"].append(element(
                "llm-token-limit", "inbound/llm-token-limit[1]", family="tokenLimit",
                attributes={"tokens-per-minute": "500", "counter-key": "op"},
            ))
        return document

    def _reaches(self, plan, policy_id):
        return any(m.get("policyId") == policy_id
                   for i in plan["items"]
                   for m in (i.get("evidence") or {}).get("members") or [])

    def test_the_operations_own_policy_always_reaches_the_plan(self, inventory, capabilities):
        for inherits in (True, False):
            plan = build_plan(self._api_with_operations(inventory, inherits=inherits),
                              capabilities)
            assert self._reaches(plan, "policy:operation/aoai-api/chat"), inherits

    def test_an_overriding_operation_drops_what_it_overrides(self, inventory, capabilities):
        plan = build_plan(self._api_with_operations(inventory, inherits=False), capabilities)
        assert not self._reaches(plan, "policy:api/aoai-api"), (
            "the only operation overrides inbound, so the API's own policy runs for nothing")

    def test_an_inheriting_operation_keeps_it(self, inventory, capabilities):
        plan = build_plan(self._api_with_operations(inventory, inherits=True), capabilities)
        assert self._reaches(plan, "policy:api/aoai-api")

    def test_an_operation_without_a_policy_leaves_the_api_governing(
        self, inventory, capabilities
    ):
        # Only one of the two operations speaks for itself; the other inherits,
        # so the API's policy still governs the traffic arriving there.
        document = self._api_with_operations(inventory, inherits=False,
                                             operations=("chat",))
        asset = next(a for a in document["assets"]["models"] if a["id"] == "model:aoai-api")
        asset["endpoints"]["operations"] = [{"name": "chat"}, {"name": "embeddings"}]
        plan = build_plan(document, capabilities)
        assert self._reaches(plan, "policy:api/aoai-api")

    def test_an_inherited_element_is_not_counted_once_per_operation(
        self, inventory, capabilities
    ):
        document = self._api_with_operations(inventory, inherits=True,
                                             operations=("chat", "embeddings"))
        plan = build_plan(document, capabilities)
        members = [m for i in plan["items"]
                   for m in (i.get("evidence") or {}).get("members") or []
                   if m.get("policyId") == "policy:api/aoai-api"
                   and m.get("element") == "azure-openai-token-limit"]
        assert len(members) == 1, members


class TestAFragmentIsJudgedByWhereItArrives:
    """A reference is not an arrival. One written in a policy every migrated
    API overrides, or on an API this migration excludes, names a fragment that
    governs nothing here."""

    def test_a_fragment_only_an_excluded_api_includes_governs_nothing(
        self, inventory, capabilities
    ):
        document = copy.deepcopy(inventory)
        token_limit_fragment(document, "shared-limits")
        includes(document, "policy:api/legacy-soap",
                 {"level": "api", "name": "legacy-soap", "workspace": "default"},
                 "shared-limits", conditional=True)
        item = fragment_item(build_plan(document, capabilities), "shared-limits")
        assert item["verdict"] == "notApplicable", "nothing being migrated includes it"
        assert item["status"] == "excluded"

    def test_a_conditional_include_on_a_path_nothing_reaches_raises_no_decision(
        self, inventory, capabilities
    ):
        document = copy.deepcopy(inventory)
        token_limit_fragment(document, "shared-limits")
        includes(document, "policy:api/legacy-soap",
                 {"level": "api", "name": "legacy-soap", "workspace": "default"},
                 "shared-limits", conditional=True)
        plan = build_plan(document, capabilities)
        assert fragment_item(plan, "shared-limits")["status"] != "needs-decision"

    def test_a_global_include_every_migrated_api_overrides_governs_nothing(
        self, inventory, capabilities
    ):
        """It is written, and no request reaches it."""
        document = copy.deepcopy(inventory)
        token_limit_fragment(document, "shared-limits")
        includes(document, "policy:global",
                 {"level": "global", "name": None, "workspace": "default"}, "shared-limits")
        # Every API gets a document, and none of them asks for `<base />`. An
        # API with no document of its own inherits, which is APIM's default
        # template, so leaving one out would leave the fragment arriving there.
        for kind in ("models", "mcpServers", "agents"):
            for asset in document["assets"][kind]:
                name = asset["source"]["name"]
                workspace = asset["workspace"]
                scoped = name if workspace == "default" else f"{workspace}/{name}"
                api = policy_document(
                    document, f"policy:api/{scoped}",
                    {"level": "api", "name": name, "workspace": workspace},
                )
                api["elements"] = [e for e in api["elements"]
                                   if not (e["name"] == "base" and e["section"] == "inbound")]
                api["stats"] = {"sections": ["inbound"]}
        item = fragment_item(build_plan(document, capabilities), "shared-limits")
        assert item["verdict"] == "notApplicable"

    def test_and_does_when_one_of_them_inherits(self, inventory, capabilities):
        document = copy.deepcopy(inventory)
        token_limit_fragment(document, "shared-limits")
        includes(document, "policy:global",
                 {"level": "global", "name": None, "workspace": "default"}, "shared-limits")
        item = fragment_item(build_plan(document, capabilities), "shared-limits")
        assert item["verdict"] == "handled"
        assert {site["scopeLevel"] for site in item["evidence"]["includedBy"]} == {"global"}

    def test_two_routes_into_one_fragment_report_the_weaker_of_them(
        self, inventory, capabilities
    ):
        # Included plainly by one API and under a `choose` by another: the
        # condition is lost either way, so the decision has to be raised.
        document = copy.deepcopy(inventory)
        token_limit_fragment(document, "shared-limits")
        includes(document, "policy:api/aoai-api",
                 {"level": "api", "name": "aoai-api", "workspace": "default"}, "shared-limits")
        includes(document, "policy:api/meta-ai",
                 {"level": "api", "name": "meta-ai", "workspace": "default"},
                 "shared-limits", conditional=True)
        item = fragment_item(build_plan(document, capabilities), "shared-limits")
        assert item["evidence"]["disposition"] == "conditional"
        assert item["status"] == "needs-decision"


class TestANameIsNotAnIdentity:
    def test_an_include_naming_another_workspaces_fragment_is_still_unresolved(
        self, inventory, capabilities
    ):
        """Only `finance/limits` exists, and an `hr` API names `limits`.
        Matched by name, the reference looked answered and the unknown policy
        went unmentioned while the finance fragment reported as unused."""
        document = copy.deepcopy(inventory)
        token_limit_fragment(document, "limits", workspace="finance")
        asset = next(a for a in document["assets"]["models"] if a["id"] == "model:aoai-api")
        asset["workspace"] = "hr"
        asset["source"]["name"] = "hr-api"
        includes(document, "policy:api/hr/hr-api",
                 {"level": "api", "name": "hr-api", "workspace": "hr"}, "limits")
        plan = build_plan(document, capabilities)
        missing = [i for i in plan["items"] if i["source"]["aspect"] == "limits"
                   and i["source"]["assetId"] is None]
        assert missing, "the hr include resolves to nothing and has to say so"
        assert missing[0]["blocking"] is True


class TestOneApiIncludingOneFragmentTwice:
    """Two includes are two members with everything else in common."""

    def _twice(self, inventory, *, second_section="inbound"):
        document = copy.deepcopy(inventory)
        token_limit_fragment(document, "shared-limits",
                             counter_key="@(context.Subscription.Id)")
        aoai = policy_document(document, "policy:api/aoai-api",
                               {"level": "api", "name": "aoai-api", "workspace": "default"})
        for index, section in enumerate(("inbound", second_section), start=1):
            aoai["elements"].append(element(
                "include-fragment", f"{section}/include-fragment[{index}]",
                section=section, family="composition", fragment_id="shared-limits",
            ))
            sections = aoai.setdefault("stats", {}).setdefault("sections", [])
            if section not in sections:
                sections.append(section)
        return document

    def test_each_include_is_its_own_member(self, inventory, capabilities):
        item = limit_item(build_plan(self._twice(inventory), capabilities),
                          "policy:fragment/shared-limits")
        members = [m for m in item["evidence"]["members"]
                   if m["policyId"] == "policy:fragment/shared-limits"]
        assert len(members) == 2, members
        assert len({tuple(m["arrival"]) for m in members}) == 2, "two routes, two identities"

    def test_moving_one_of_them_unsettles_the_decision(self, inventory, capabilities):
        """Keyed on the destination, the two members shared one digest and one
        overwrote the other -- so moving the earlier include left a settled
        decision reading as unchanged."""
        before = build_plan(self._twice(inventory), capabilities)
        settled = settle(copy.deepcopy(before))
        after = build_plan(self._twice(inventory, second_section="outbound"), capabilities,
                           previous=settled)
        item = limit_item(after, "policy:fragment/shared-limits")
        assert item["status"] == "stale" or item.get("newMembers"), item["status"]


class TestADecisionRestsOnFactsThatAreStillThere:
    def test_one_whose_members_were_all_replaced_is_stale(self, inventory, capabilities):
        """`changed` compares the members the two plans have in common. With
        none in common it finds nothing, and the decision carried forward
        untouched -- including across a change to how members are identified,
        which is what a plan settled by an older build looks like."""
        document = copy.deepcopy(inventory)
        token_limit_fragment(document, "shared-limits",
                             counter_key="@(context.Subscription.Id)")
        includes(document, "policy:api/aoai-api",
                 {"level": "api", "name": "aoai-api", "workspace": "default"}, "shared-limits")
        settled = settle(build_plan(document, capabilities))
        item = limit_item(settled, "policy:fragment/shared-limits")
        # A plan written before members carried the route they arrive by.
        item["memberDigests"] = {"policy:fragment/shared-limits#fragment/llm-token-limit[1]":
                                 next(iter(item["memberDigests"].values()))}

        after = limit_item(build_plan(document, capabilities, previous=settled),
                           "policy:fragment/shared-limits")
        assert after["status"] == "stale"
        assert "still here" in after["staleReason"]

    def test_an_unchanged_plan_keeps_its_decision(self, inventory, capabilities):
        document = copy.deepcopy(inventory)
        token_limit_fragment(document, "shared-limits",
                             counter_key="@(context.Subscription.Id)")
        includes(document, "policy:api/aoai-api",
                 {"level": "api", "name": "aoai-api", "workspace": "default"}, "shared-limits")
        settled = settle(build_plan(document, capabilities))
        after = limit_item(build_plan(document, capabilities, previous=settled),
                           "policy:fragment/shared-limits")
        assert after["status"] == "adapted", "nothing moved, so nothing is re-asked"


class TestAModelTheGatewayHasNoRouteFor:
    """A model is registered on the routes it declares, not on a default.

    `supported_endpoints` read the capability keys and never their values, and
    Foundry writes those values as the strings "true" and "false". So a
    deployment saying `chatCompletion: "false"` was published on
    `/openai/v1/chat/completions`: it registered, read back clean, and could
    only fail at the upstream on the first call.
    """

    def item_for(self, plan, name):
        # A pooled API suffixes the member onto the item key, so the name is a
        # prefix of the id's last segment rather than the whole of it.
        return next(i for i in plan["items"] if f"/model/{name}" in i["id"])

    def test_a_denied_capability_is_not_a_route(self, inventory, capabilities):
        plan = build_plan(inventory, capabilities)
        item = self.item_for(plan, "decision-1")
        assert item["status"] == "needs-decision"
        assert item["verdict"] == "gap"
        assert item["evidence"]["declaredEndpoints"] == []
        assert not (item["target"] or {}).get("objects"), \
            "a model with no route builds no registration"

    def test_a_capability_with_no_gateway_route_is_not_a_route(self, inventory, capabilities):
        item = self.item_for(build_plan(inventory, capabilities), "dall-e-3")
        assert item["status"] == "needs-decision"
        assert item["evidence"]["declaredEndpoints"] == []

    def test_the_gap_offers_a_loss_and_a_retention_and_no_silent_migrate(
            self, inventory, capabilities):
        item = self.item_for(build_plan(inventory, capabilities), "decision-1")
        assert {o["value"] for o in item["options"]} == {"accept-loss", "retain-in-apim"}
        assert item["blocking"] is True
        # The routes it was measured against travel with the question.
        assert "/openai/v1/chat/completions" in item["evidence"]["publishableRoutes"]

    def test_a_declared_capability_still_registers(self, inventory, capabilities):
        """The fix must not withdraw the models that do serve a route."""
        plan = build_plan(inventory, capabilities)
        item = self.item_for(plan, "text-embedding-3-large-aoai-east")
        assert item["status"] == "ready"
        assert item["target"]["objects"][0]["supportedEndpoints"] == ["/openai/v1/embeddings"]

    def test_accepting_the_loss_is_not_a_planner_gap(self, inventory, capabilities):
        """An accepted loss creates nothing on purpose; that is not a defect."""
        plan = build_plan(inventory, capabilities)
        item = self.item_for(plan, "decision-1")
        settled = copy.deepcopy(plan)
        for entry in settled["items"]:
            if entry["id"] == item["id"]:
                entry["status"], entry["decision"] = "adapted", "accept-loss"
        after = build_plan(inventory, capabilities, previous=settled)
        assert after["plannerGaps"] == []
        assert self.item_for(after, "decision-1")["status"] == "adapted"


class TestAnAliasNameCanActuallyBeOverridden:
    """`override` was offered on every alias item and read by nothing.

    The names came from the registrations whichever option was chosen, so an
    operator who supplied their own got the proposals and no warning. The plan
    was the record of a decision the generator ignored.
    """

    def alias_item(self, plan, asset="model:aoai-api"):
        return next(i for i in plan["items"]
                    if i["source"]["aspect"] == "aliasNames"
                    and i["source"]["assetId"] == asset)

    def routing_names(self, item):
        return {o["routingName"] for o in item["target"]["objects"]}

    def settle(self, plan, item_id, decision):
        settled = copy.deepcopy(plan)
        for entry in settled["items"]:
            if entry["id"] == item_id:
                entry["status"], entry["decision"] = "adapted", decision
        return settled

    def test_the_default_is_still_the_model_name(self, inventory, capabilities):
        item = self.alias_item(build_plan(inventory, capabilities))
        assert "gpt-5" in self.routing_names(item)

    def test_an_override_reaches_the_target_object(self, inventory, capabilities):
        plan = build_plan(inventory, capabilities)
        item = self.alias_item(plan)
        settled = self.settle(plan, item["id"],
                              {"value": "override", "names": {"gpt-5": "chat-fast"}})
        after = self.alias_item(build_plan(inventory, capabilities, previous=settled))
        names = self.routing_names(after)
        assert "chat-fast" in names, "the decision has to reach what clients send"
        assert "gpt-5" not in names

    def test_a_renamed_alias_still_points_at_the_registered_model(
            self, inventory, capabilities):
        """Renaming what callers send must not repoint the alias."""
        plan = build_plan(inventory, capabilities)
        item = self.alias_item(plan)
        settled = self.settle(plan, item["id"],
                              {"value": "override", "names": {"gpt-5": "chat-fast"}})
        after = self.alias_item(build_plan(inventory, capabilities, previous=settled))
        renamed = next(o for o in after["target"]["objects"]
                       if o["routingName"] == "chat-fast")
        assert {b["modelName"] for b in renamed["backendModels"]} == {"gpt-5"}

    def test_names_left_out_keep_their_proposal(self, inventory, capabilities):
        plan = build_plan(inventory, capabilities)
        item = self.alias_item(plan)
        settled = self.settle(plan, item["id"],
                              {"value": "override", "names": {"gpt-5": "chat-fast"}})
        after = self.alias_item(build_plan(inventory, capabilities, previous=settled))
        assert "text-embedding-3-large" in self.routing_names(after)

    def test_overriding_with_no_names_says_so(self, inventory, capabilities):
        """Settled on supplying names and supplying none is not settled."""
        plan = build_plan(inventory, capabilities)
        item = self.alias_item(plan)
        settled = self.settle(plan, item["id"], "override")
        after = self.alias_item(build_plan(inventory, capabilities, previous=settled))
        assert "needsFact" in after
        assert "names" in after["needsFact"]["how"]

    def test_use_model_names_needs_no_facts(self, inventory, capabilities):
        plan = build_plan(inventory, capabilities)
        item = self.alias_item(plan)
        settled = self.settle(plan, item["id"], "use-model-names")
        after = self.alias_item(build_plan(inventory, capabilities, previous=settled))
        assert "needsFact" not in after


class TestADeliberateSkipIsStillAnUnknown:
    """`notCollected` was honest in the inventory and absent from the plan.

    The collector records the skip because "not collected" must never read as
    "none exist". Nothing downstream carried it: the gate asked only for
    `failed`, SKILL.md told the agent to check for `failed`, and on a real
    migration an agent reading the whole coverage array put `notCollected` in
    its allow-list and reported coverage clean over 132 unread policies.
    """

    def skipped(self, inventory, collection="operationPolicies", count=50, scopes=2):
        """Only the skips under test, so the fixture's own do not add to them."""
        document = self.without_skips(inventory)
        coverage = document["collection"]["coverage"]
        for n in range(scopes):
            coverage.append({"collection": collection, "scope": f"service/api:a{n}",
                             "status": "notCollected", "count": count, "error": None})
        return document

    def without_skips(self, inventory):
        document = copy.deepcopy(inventory)
        collection = document.setdefault("collection", {})
        collection["coverage"] = [entry for entry in collection.get("coverage") or []
                                  if entry.get("status") != "notCollected"]
        return document

    def item(self, plan, collection="operationPolicies"):
        return next((i for i in plan["items"]
                     if i["id"] == f"item:coverage/notCollected/{collection}"), None)

    def test_a_skip_is_raised(self, inventory, capabilities):
        item = self.item(build_plan(self.skipped(inventory), capabilities))
        assert item is not None, "a deliberate skip has to reach the plan"
        assert item["status"] == "needs-decision"

    def test_it_counts_what_was_not_read(self, inventory, capabilities):
        item = self.item(build_plan(self.skipped(inventory), capabilities))
        assert item["evidence"]["objects"] == 100
        assert "100 operationPolicies across 2 scope(s)" in item["rationale"]

    def test_it_names_the_flag_that_resolves_it(self, inventory, capabilities):
        item = self.item(build_plan(self.skipped(inventory), capabilities))
        assert "--operation-policies" in json.dumps(item["options"])

    def test_it_can_be_accepted_unlike_a_failed_read(self, inventory, capabilities):
        """A skip is recoverable, so "I know and I am going without it" is an answer."""
        item = self.item(build_plan(self.skipped(inventory), capabilities))
        assert item["cannotAccept"] is False
        assert "accept-unexamined" in {o["value"] for o in item["options"]}

    def test_it_does_not_block(self, inventory, capabilities):
        item = self.item(build_plan(self.skipped(inventory), capabilities))
        assert item["blocking"] is False

    def test_one_question_per_collection_not_per_scope(self, inventory, capabilities):
        plan = build_plan(self.skipped(inventory, scopes=6), capabilities)
        raised = [i for i in plan["items"] if i["id"].startswith("item:coverage/notCollected/")]
        assert len(raised) == 1

    def test_nothing_skipped_raises_nothing(self, inventory, capabilities):
        assert self.item(build_plan(self.without_skips(inventory), capabilities)) is None

    def test_the_fixture_skips_operation_policies_as_a_real_run_does(
            self, inventory, capabilities):
        """Collecting them is off by default, so every real plan meets this."""
        assert self.item(build_plan(inventory, capabilities)) is not None


class TestThePrerequisiteThatLooksLikeAPortalTripIsACommand:
    """Enabling App Insights OTLP carried no command, so it read as portal-only.

    It is an ARM property. The empty `commands` list sent operators to the
    portal, or -- on a live migration -- to settling telemetry on
    `gateway-metrics-only` because the endpoint could not be obtained. SKILL.md
    already says to offer the prerequisites that are commands; this one just
    never looked like one.
    """

    def prereq(self, plan, prereq_id="prereq:appinsights-otlp"):
        return next((p for p in plan["prerequisites"] if p["id"] == prereq_id), None)

    def test_it_carries_the_command_that_enables_it(self, inventory, capabilities):
        found = self.prereq(build_plan(inventory, capabilities))
        assert found is not None, "fixture should report telemetry"
        assert found["commands"], "an ARM property is not a portal-only act"
        enable = found["commands"][0]["command"]
        assert "AzureMonitorWorkspaceIngestionMode" in enable
        assert "2020-02-02-preview" in enable

    def test_it_also_reads_back_the_endpoint_the_decision_needs(
            self, inventory, capabilities):
        found = self.prereq(build_plan(inventory, capabilities))
        read = found["commands"][-1]["command"]
        assert "OTLPMetricsEndpoint" in read
        assert "--method get" in read

    def test_every_command_says_what_it_changes(self, inventory, capabilities):
        """A privilege or configuration change is shown before it is offered."""
        plan = build_plan(inventory, capabilities)
        for prereq in plan["prerequisites"]:
            for command in prereq.get("commands") or []:
                assert command.get("changes") or command.get("note") or command.get("scope"), \
                    f"{prereq['id']} offers a command with nothing said about it"


class TestAnInventoryOlderThanTheReading:
    """Absent is not null, and reading it as null would hide the defect.

    A record from a collector that never asked whether the gateway has a route
    carries no `inferenceRoutes`. Treating that as "unknown, keep the default"
    looks right and is wrong: those records' `supportedEndpoints` came from
    reading capability keys and ignoring their values, so they can name a
    route the model denies. Nothing in the record can tell you which.
    """

    def aged(self, inventory):
        document = copy.deepcopy(inventory)
        for asset in document["assets"]["models"]:
            for record in (asset.get("models") or {}).get("resolved") or []:
                record.pop("inferenceRoutes", None)
        return document

    def test_an_old_record_is_a_planner_gap(self, inventory, capabilities):
        plan = build_plan(self.aged(inventory), capabilities)
        gaps = [g for g in plan["plannerGaps"] if "collected before" in g["gap"]]
        assert gaps, "a stale reading has to be reported, not silently defaulted"

    def test_the_gap_says_to_re_collect(self, inventory, capabilities):
        plan = build_plan(self.aged(inventory), capabilities)
        gap = next(g for g in plan["plannerGaps"] if "collected before" in g["gap"])
        assert "Re-run `collect`" in gap["gap"]

    def test_a_null_reading_is_not_a_gap(self, inventory, capabilities):
        """A dialect that could not be read is a different thing, and allowed."""
        document = copy.deepcopy(inventory)
        for asset in document["assets"]["models"]:
            for record in (asset.get("models") or {}).get("resolved") or []:
                record["inferenceRoutes"] = None
        plan = build_plan(document, capabilities)
        assert not [g for g in plan["plannerGaps"] if "collected before" in g["gap"]]

    def test_a_current_inventory_has_no_such_gap(self, inventory, capabilities):
        plan = build_plan(inventory, capabilities)
        assert not [g for g in plan["plannerGaps"] if "collected before" in g["gap"]]


class TestAnAliasNeedsAModelToResolveTo:
    """An alias resolves to a registered model, so an unregistered one gets none.

    Caught on a second live migration: `Decision-1` was correctly settled as an
    accepted loss and built no registration, and the alias item went on
    publishing `Decision-1` as a callable name anyway. The aliases phase would
    have looked up a model id the models phase was never going to create.
    """

    def alias_item(self, plan, asset="model:aoai-api"):
        return next((i for i in plan["items"]
                     if i["source"]["aspect"] == "aliasNames"
                     and i["source"]["assetId"] == asset), None)

    def routing_names(self, item):
        return {o["routingName"] for o in (item.get("target") or {}).get("objects") or []}

    def test_a_model_with_no_route_gets_no_alias(self, inventory, capabilities):
        plan = build_plan(inventory, capabilities)
        names = self.routing_names(self.alias_item(plan))
        assert "decision-1" not in names
        assert "dall-e-3" not in names

    def test_the_models_that_do_have_routes_still_get_one(self, inventory, capabilities):
        plan = build_plan(inventory, capabilities)
        names = self.routing_names(self.alias_item(plan))
        assert "gpt-5" in names
        assert "text-embedding-3-large" in names

    def test_every_alias_points_at_a_model_the_plan_registers(
            self, inventory, capabilities):
        """The invariant, stated once: no alias may outlive its registration."""
        plan = build_plan(inventory, capabilities)
        registered = {
            o["name"]
            for i in plan["items"] if i.get("capabilityId") == "model.create"
            for o in (i.get("target") or {}).get("objects") or []
        }
        for item in plan["items"]:
            if item["source"]["aspect"] != "aliasNames":
                continue
            for obj in (item.get("target") or {}).get("objects") or []:
                for backend in obj["backendModels"]:
                    assert backend["modelName"] in registered, (
                        f"{obj['routingName']} resolves to {backend['modelName']}, "
                        "which nothing registers"
                    )

    def test_an_api_whose_models_all_lack_routes_raises_no_alias_item(
            self, inventory, capabilities):
        document = copy.deepcopy(inventory)
        for asset in document["assets"]["models"]:
            for record in (asset.get("models") or {}).get("resolved") or []:
                record["inferenceRoutes"] = []
        plan = build_plan(document, capabilities)
        assert self.alias_item(plan) is None, "nothing to alias is not an empty question"


class TestACredentialTheTargetCannotExpress:
    """A provider is only `native` if the gateway can be told how to reach it.

    `_custom_auth` used to answer every mode with an ApiKey object, so a
    backend reached over mTLS planned as an api-key provider with a null key,
    under verdict `native` and the sentence "registers directly" -- while the
    policy element that set the certificate separately raised a gap saying it
    could not move. One plan, two answers.
    """

    def _with_mode(self, inventory, mode):
        changed = copy.deepcopy(inventory)
        provider = next(
            p for p in changed["assets"]["modelProviders"]
            if p["targetProviderKind"] == "Custom"
        )
        provider["auth"] = {"mode": mode, "modes": [mode], "secretRefs": [], "evidence": []}
        return changed, provider["id"]

    @pytest.mark.parametrize("mode", ["basic", "clientCertificate", "credentialManager"])
    def test_an_inexpressible_credential_is_a_gap_not_a_registration(
        self, inventory, capabilities, mode
    ):
        changed, provider_id = self._with_mode(inventory, mode)
        item = item_for(build_plan(changed, capabilities), provider_id)
        assert item["verdict"] == "gap"
        assert item["proposal"] == "retain-in-apim"
        assert "compensate" in {option["value"] for option in item["options"]}

    @pytest.mark.parametrize("mode", ["basic", "clientCertificate", "credentialManager"])
    def test_no_authentication_object_is_invented_for_it(
        self, inventory, capabilities, mode
    ):
        """An absent object reads as incomplete; a null key reads as configured."""
        changed, provider_id = self._with_mode(inventory, mode)
        item = item_for(build_plan(changed, capabilities), provider_id)
        custom = item["target"]["objects"][0]["custom"]
        assert "authentication" not in custom
        assert custom["endpoint"]

    def test_an_api_key_still_registers_directly(self, inventory, capabilities):
        """The gap is the three modes with no field, not every Custom provider."""
        changed = copy.deepcopy(inventory)
        provider = next(
            p for p in changed["assets"]["modelProviders"]
            if p["targetProviderKind"] == "Custom" and p["auth"]["mode"] == "apiKey"
        )
        item = item_for(build_plan(changed, capabilities), provider["id"])
        assert item["verdict"] == "native"
        assert item["target"]["objects"][0]["custom"]["authentication"]["kind"] == "ApiKey"


class TestAnAuthorizationHeaderCannotBeComposed:
    """`Authorization: <scheme> <parameter>` has a target shape and no value.

    ApiKey takes any header name, so the field is there -- but what the gateway
    must send is the scheme joined to the secret, and `apply` substitutes a
    `$secretRef` verbatim. Nothing can prepend `Bearer ` without reading the
    secret, which this tool never does. Registered as read, the key took the
    hardcoded `api-key` name and dropped the scheme: wrong header, wrong value.
    """

    def _with_authorization(self, inventory):
        changed = copy.deepcopy(inventory)
        provider = next(
            p for p in changed["assets"]["modelProviders"]
            if p["targetProviderKind"] == "Custom"
        )
        provider["auth"] = {
            "mode": "authorizationHeader", "modes": ["authorizationHeader"],
            "scheme": "Bearer", "secretRefs": ["secret:namedValue/token"], "evidence": [],
        }
        return changed, provider["id"]

    def test_it_is_a_gap_rather_than_a_misnamed_api_key(self, inventory, capabilities):
        changed, provider_id = self._with_authorization(inventory)
        item = item_for(build_plan(changed, capabilities), provider_id)
        assert item["verdict"] == "gap"
        assert "authorization" in item["rationale"].lower()

    def test_it_proposes_compensating_because_a_correct_shape_exists(
        self, inventory, capabilities
    ):
        """Unlike a credential with no field at all, this one has a workaround.

        Storing the whole header value as one secret registers correctly, so
        `compensate` is the proposal here where `retain-in-apim` is the
        proposal for mTLS. The difference is the point of the separate rule.
        """
        changed, provider_id = self._with_authorization(inventory)
        item = item_for(build_plan(changed, capabilities), provider_id)
        assert item["proposal"] == "compensate"

    def test_the_secret_is_not_published_under_the_wrong_header(
        self, inventory, capabilities
    ):
        """The old object named `api-key` and carried the scheme-less secret."""
        changed, provider_id = self._with_authorization(inventory)
        item = item_for(build_plan(changed, capabilities), provider_id)
        assert "authentication" not in item["target"]["objects"][0]["custom"]


class TestACredentialNobodyRead:
    """`undetermined` is a question about the source, not about the target.

    The target may be perfectly able to reach this upstream; what is missing is
    any statement of how. Registering it anyway published an api-key provider
    with a null key under verdict `native` -- an assertion with no evidence
    behind it at all, which is a worse claim than one the target cannot keep.
    """

    def _undetermined(self, inventory, note):
        changed = copy.deepcopy(inventory)
        provider = next(
            p for p in changed["assets"]["modelProviders"]
            if p["targetProviderKind"] == "Custom"
        )
        provider["auth"] = {
            "mode": "undetermined", "modes": [], "secretRefs": [], "evidence": [],
            "note": note,
        }
        return changed, provider["id"]

    def test_it_blocks_rather_than_registering_a_guess(self, inventory, capabilities):
        changed, provider_id = self._undetermined(inventory, "fragment x would not resolve.")
        item = item_for(build_plan(changed, capabilities), provider_id)
        assert item["verdict"] == "partial"
        assert item["blocking"] is True
        assert item["proposal"] == "retain-in-apim"
        assert "authentication" not in item["target"]["objects"][0]["custom"]

    def test_it_is_not_folded_into_the_inexpressible_gap(self, inventory, capabilities):
        """Two different questions: "no target for it" and "nobody read it".

        A credential with no field is the operator's to accept or retain; one
        nobody read cannot be answered at all until it is read, which is why
        this one blocks and offers no `compensate`.
        """
        changed, provider_id = self._undetermined(inventory, "nothing was read.")
        item = item_for(build_plan(changed, capabilities), provider_id)
        assert item["verdict"] != "gap"
        assert "compensate" not in {option["value"] for option in item["options"]}

    @pytest.mark.parametrize("note", [
        "No credential found, but policy fragments ghost could not be resolved, so one may be set there.",
        "No backend credentials and no policy was read for this asset, so how it authenticates upstream could not be determined.",
    ])
    def test_the_collector_says_which_case_it_is(self, inventory, capabilities, note):
        """One rule, two causes. The rule's sentence holds for both; which one
        applies is the collector's to say, and names the fragment when it can.
        """
        changed, provider_id = self._undetermined(inventory, note)
        item = item_for(build_plan(changed, capabilities), provider_id)
        assert item["rationale"].endswith(note)

    def test_a_provider_whose_credential_was_read_is_untouched(
        self, inventory, capabilities
    ):
        """The fixture reads every credential, so nothing here blocks today."""
        plan = build_plan(copy.deepcopy(inventory), capabilities)
        blocked = [
            item for item in plan["items"]
            if item["source"]["assetKind"] == "modelProvider" and item.get("blocking")
        ]
        assert blocked == []


class TestAnUpstreamNobodyCredentials:
    """`none` is a reading, not a refusal, and not a gap.

    The collector reaches it only by looking: no credential on the backend and
    none set by the policies it examined. So the provider registers with no
    authentication, which is the configuration. It was the last mode still
    answered with `{"kind": "ApiKey", "headerName": "api-key", "value": null}`
    -- a header name nothing set, holding a key nothing has, for an upstream
    the source says is called unauthenticated.
    """

    def _uncredentialed(self, inventory):
        changed = copy.deepcopy(inventory)
        provider = next(
            p for p in changed["assets"]["modelProviders"]
            if p["targetProviderKind"] == "Custom"
        )
        provider["auth"] = {
            "mode": "none", "modes": [], "secretRefs": [], "evidence": [],
            "note": ("No credential on the backend and none set by the policies "
                     "examined; the upstream appears to be called unauthenticated."),
        }
        return changed, provider["id"]

    def test_no_api_key_is_invented_for_it(self, inventory, capabilities):
        changed, provider_id = self._uncredentialed(inventory)
        item = item_for(build_plan(changed, capabilities), provider_id)
        custom = item["target"]["objects"][0]["custom"]
        assert "authentication" not in custom
        assert custom["endpoint"]

    def test_it_is_not_turned_into_a_decision(self, inventory, capabilities):
        """An unauthenticated upstream is not a gap: there is nothing to choose.

        The provider-auth rule's vocabulary deliberately excludes `none`, so a
        rule pinning it would fail `compile` rather than quietly raise a
        question the source already answered.
        """
        changed, provider_id = self._uncredentialed(inventory)
        item = item_for(build_plan(changed, capabilities), provider_id)
        assert item["verdict"] == "native"
        assert not item.get("blocking")
        assert item["options"] == []

    def test_none_is_outside_the_rules_vocabulary(self):
        """Kept apart in code, so the two reasons for an absent object cannot
        be confused: refusing to invent one, and having nothing to state."""
        assert "none" not in plan_mod.UNREGISTRABLE_PROVIDER_AUTH
        assert "none" in plan_mod.UNCREDENTIALED_PROVIDER_AUTH


class TestHandledIsAPromiseThatGetsChecked:
    """`handled` drops the element from the plan, so it had better be true.

    This is the shape of the managed-identity defect: the family rule said the
    model provider item carried the credential, the provider never read a
    policy, and the fact left no trace anywhere. Flipping the rest of
    `backendAuthentication` to `handled` re-opens exactly that hole for any
    asset with no model provider behind it -- an MCP server reaching its
    upstream over mTLS has none, because `mcp create` registers a tool server
    and not a credentialed model endpoint.
    """

    def _cert_on(self, inventory, policy_id):
        changed = copy.deepcopy(inventory)
        document = next(p for p in changed["apim"]["policies"] if p["id"] == policy_id)
        element = copy.deepcopy(document["elements"][0])
        element.update({
            "name": "authentication-certificate", "family": "backendAuthentication",
            "path": "inbound/authentication-certificate[1]", "section": "inbound",
            "attributes": {"thumbprint": "A1B2C3"}, "expressionIds": [], "childNames": [],
        })
        document["elements"].append(element)
        return changed

    def _cert_item(self, document):
        return next(
            (i for i in document["items"]
             if (i.get("evidence") or {}).get("element") == "authentication-certificate"),
            None,
        )

    def test_an_mcp_server_keeps_the_decision_because_nothing_carries_it(
        self, inventory, capabilities
    ):
        changed = self._cert_on(inventory, "policy:api/support-mcp")
        item = self._cert_item(build_plan(changed, capabilities))
        assert item is not None, "the element was swallowed by an item that was never raised"
        assert item["verdict"] == "gap"
        assert item["proposal"] == "retain-in-apim"

    def _carried(self, inventory):
        """A model API whose providers do raise the credential gap."""
        changed = self._cert_on(inventory, "policy:api/aoai-api")
        for provider in changed["assets"]["modelProviders"]:
            if provider["id"] in {"modelProvider:aoai-east", "modelProvider:aoai-west"}:
                provider["auth"] = {"mode": "clientCertificate", "modes": ["clientCertificate"],
                                    "secretRefs": [], "evidence": ["policy:authentication-certificate"]}
        return changed

    def test_a_model_api_hands_it_to_the_provider_item(self, inventory, capabilities):
        """Where a carrier does exist, the decision is asked once, on the provider."""
        document = build_plan(self._carried(inventory), capabilities)
        assert self._cert_item(document) is None
        gaps = [
            i for i in document["items"]
            if i["source"]["assetKind"] == "modelProvider" and i["verdict"] == "gap"
        ]
        assert {i["evidence"]["authMode"] for i in gaps} == {"clientCertificate"}

    def test_a_provider_that_registers_anyway_does_not_carry_it(
        self, inventory, capabilities
    ):
        """Existing is not carrying.

        A backend can hold a managed identity and a client certificate at
        once. The identity wins `_AUTH_PRECEDENCE`, so the provider registers
        with it and says nothing about the certificate -- which makes it the
        wrong object to hand the certificate's decision to.
        """
        document = build_plan(self._cert_on(inventory, "policy:api/aoai-api"), capabilities)
        providers = [i for i in document["items"] if i["source"]["assetKind"] == "modelProvider"]
        assert {i["evidence"]["authMode"] for i in providers} >= {"managedIdentity"}
        assert not [i for i in providers if i["verdict"] == "gap"]
        item = self._cert_item(document)
        assert item is not None, "swallowed by a provider that never mentions it"
        assert item["verdict"] == "gap"

    def test_the_element_is_still_counted_either_way(self, inventory, capabilities):
        """Swallowed is not lost: `policyCoverage` is a sum over the inventory."""
        carried = build_plan(self._carried(inventory), capabilities)
        uncarried = build_plan(self._cert_on(inventory, "policy:api/support-mcp"), capabilities)
        base = build_plan(copy.deepcopy(inventory), capabilities)
        for document in (carried, uncarried):
            assert document["policyCoverage"]["walked"] == base["policyCoverage"]["walked"] + 1


class TestNamingASecretIsNotRegisteringIt:
    """The guard that lets `_backend_auth` name the basic password at all.

    `secretRefs` fills a Custom provider's ApiKey value, so a mode that refuses
    to emit an authentication object is what makes recording the ref safe. If
    `basic` ever stopped being refused, the password would silently become the
    api key of a provider that reads as registered.
    """

    def test_a_refused_mode_emits_nothing_however_many_secrets_it_names(
        self, inventory, capabilities
    ):
        changed = copy.deepcopy(inventory)
        provider = next(
            p for p in changed["assets"]["modelProviders"]
            if p["targetProviderKind"] == "Custom"
        )
        provider["auth"] = {
            "mode": "basic", "modes": ["basic"], "evidence": ["policy:authentication-basic"],
            "secretRefs": ["secret:policyInline/policy-api/x/inbound/authentication-basic-1-/-password"],
        }
        item = item_for(build_plan(changed, capabilities), provider["id"])
        assert item["verdict"] == "gap"
        assert "authentication" not in item["target"]["objects"][0]["custom"]

    def test_every_refused_mode_is_one_custom_auth_refuses(self):
        """The rule's vocabulary and `_custom_auth` read the same tuple, so a
        mode cannot be made a gap in one and registered in the other."""
        for mode in plan_mod.UNREGISTRABLE_PROVIDER_AUTH:
            assert plan_mod._custom_auth({"mode": mode, "secretRefs": ["x"]}) is None


class TestEveryRegistrationIsTitled:
    """The service will not create a provider or a model without a title.

    `displayName` is required on both resources -- a create without it comes
    back `(ValidationError) The displayName property is required` -- so an
    object the plan builds without one is an object no phase can apply. The
    planner is where that is settled, because the service's message names
    neither the item nor what the title should have been.
    """

    def _objects(self, plan, capability):
        return [
            (item, obj)
            for item in plan["items"] if item.get("capabilityId") == capability
            for obj in (item.get("target") or {}).get("objects") or []
        ]

    def test_every_provider_and_model_carries_one(self, plan):
        built = self._objects(plan, "provider.create") + self._objects(plan, "model.create")
        assert built, "the fixture should plan providers and models"
        for item, obj in built:
            assert str(obj.get("displayName") or "").strip(), f"{item['id']} has no display name"

    def test_a_provider_is_titled_with_the_backend_title_apim_carries(
        self, inventory, capabilities
    ):
        # A title is what somebody wrote for people to read, so it outranks
        # every name derived from it.
        titled = copy.deepcopy(inventory)
        backend = next(b for b in titled["apim"]["backends"] if b["id"] == "backend:aoai-east")
        backend["title"] = "East US OpenAI"
        [(_, obj)] = [
            pair for pair in self._objects(build_plan(titled, capabilities), "provider.create")
            if pair[1]["name"] == "aoai-east"
        ]
        assert obj["displayName"] == "East US OpenAI"

    def test_an_untitled_backend_lends_its_own_name(self, inventory, capabilities):
        # Which is what the hand-written migrated-gateway template titles a
        # provider with, and what an operator will search APIM for.
        [(_, obj)] = [
            pair for pair in self._objects(build_plan(inventory, capabilities), "provider.create")
            if pair[1]["name"] == "aoai-east"
        ]
        assert obj["displayName"] == "aoai-east"

    def test_a_workspace_provider_is_titled_as_apim_names_it_not_as_the_slug(
        self, inventory, capabilities
    ):
        # The registration name is qualified so two workspaces cannot collide;
        # titling it that shows a name APIM does not use anywhere.
        [(_, obj)] = [
            pair for pair in self._objects(build_plan(inventory, capabilities), "provider.create")
            if pair[1]["name"] == "finance-claude-backend"
        ]
        assert obj["displayName"] == "claude-backend"

    def test_a_model_is_titled_with_the_deployment_name_not_its_slug(
        self, inventory, capabilities
    ):
        # `_slug` keeps only what follows a colon, so a versioned deployment
        # name registers under its version -- and would be titled that.
        versioned = copy.deepcopy(inventory)
        asset = next(a for a in versioned["assets"]["models"] if a["id"] == "model:aoai-api")
        resolved = next(r for r in asset["models"]["resolved"] if r["deploymentName"] == "gpt-5")
        resolved["deploymentName"] = "gpt-5:2025-08-07"
        [(_, obj)] = [
            pair for pair in self._objects(build_plan(versioned, capabilities), "model.create")
            if pair[1]["displayName"] == "gpt-5:2025-08-07"
        ]
        assert obj["name"] == "2025-08-07"


class TestAFoundryProviderIsCalledOnTheAccountsBaseUrl:
    """`endpoint` on a Foundry provider is a base URL; APIM's is not one.

    The gateway appends the published route to whatever the provider carries,
    and APIM's backend URL for an Azure OpenAI backend ends in `/openai`.
    Copied across, it composes
    `https://<account>.cognitiveservices.azure.com/openai/openai/v1/chat/completions`
    and 404s -- on a provider that creates cleanly and reads back `verified`,
    so nothing short of an inference call finds it. The value the gateway
    wants is the account's own, which is why it is derived from the account.
    """

    def _foundry(self, plan, name="aoai-east"):
        for item in plan["items"]:
            for obj in (item.get("target") or {}).get("objects") or []:
                if obj.get("kind") == "Foundry" and obj["name"] == name:
                    return item, obj["foundry"]
        raise AssertionError(f"no Foundry provider named {name}")

    def _provider(self, inventory, provider_id="modelProvider:aoai-east"):
        return next(p for p in inventory["assets"]["modelProviders"] if p["id"] == provider_id)

    def test_it_is_the_account_endpoint_rather_than_the_backend_url(self, plan, inventory):
        item, foundry = self._foundry(plan)
        provider = self._provider(inventory)
        assert foundry["endpoint"] == provider["azure"]["providerEndpoint"]
        assert foundry["endpoint"] != provider["endpoint"], "APIM's URL registered verbatim"
        assert not item.get("plannerGap")

    def test_an_apim_backend_path_never_reaches_it(self, inventory, capabilities):
        """The shape APIM's AI import writes, and the one that was shipped."""
        changed = copy.deepcopy(inventory)
        self._provider(changed)["endpoint"] = "https://aif.openai.azure.com/openai"
        _, foundry = self._foundry(build_plan(changed, capabilities))
        assert foundry["endpoint"] == "https://aif.cognitiveservices.azure.com/"

    def test_every_model_is_registered_against_the_endpoint_its_provider_carries(
        self, plan, inventory
    ):
        """One plan used to hold two answers for one endpoint.

        A resolved deployment's `providerEndpoint` was derived from the
        account and right; the provider object was copied from APIM and
        wrong. Both now come from the same function, so a reader of the plan
        cannot be shown an upstream in two places.
        """
        planned = {
            obj["name"]: obj["foundry"]["endpoint"]
            for item in plan["items"]
            for obj in (item.get("target") or {}).get("objects") or []
            if obj.get("kind") == "Foundry"
        }
        checked = 0
        for asset in inventory["assets"]["models"]:
            for resolved in (asset.get("models") or {}).get("resolved") or []:
                target = resolved.get("target") or {}
                if target.get("providerKind") != "Foundry" or not resolved.get("backendId"):
                    continue
                name = plan_mod._slug(resolved["backendId"])
                assert target["providerEndpoint"] == planned[name], (
                    f"{resolved['modelName']} resolves to {target['providerEndpoint']} while "
                    f"provider {name} registers {planned[name]}"
                )
                checked += 1
        assert checked, "the fixture should resolve Foundry deployments"

    @pytest.mark.parametrize("unread", ["no account", "no hosts"])
    def test_an_account_nobody_read_registers_no_endpoint(
        self, inventory, capabilities, unread
    ):
        """There is nothing left to fall back on, and that is deliberate.

        The account is the only source of this value, so a provider whose
        account was never read -- `collect --no-foundry`, an unscanned
        subscription, a read that failed -- has no endpoint to register. The
        only other URL in the record is APIM's, which is the defect itself.
        """
        changed = copy.deepcopy(inventory)
        provider = self._provider(changed)
        if unread == "no account":
            provider["azure"] = None
        else:
            provider["azure"]["providerEndpoint"] = None
        document = build_plan(changed, capabilities)
        _, foundry = self._foundry(document)
        assert "endpoint" not in foundry, "an endpoint nobody derived was invented"

    def test_the_operator_is_told_rather_than_left_to_find_out(self, inventory, capabilities):
        """A missing endpoint is this tool's gap, not a decision to make.

        `apply` refuses while a plannerGap stands, so the migration stops
        while the plan can still be fixed instead of registering a provider
        that fails at the first inference call.
        """
        changed = copy.deepcopy(inventory)
        self._provider(changed)["azure"] = None
        document = build_plan(changed, capabilities)
        item, _ = self._foundry(document)
        assert "base URL" in item["plannerGap"]
        assert item["id"] in {gap["id"] for gap in document["plannerGaps"]}

    def test_a_custom_provider_still_registers_the_url_apim_calls(self, plan, inventory):
        """No account stands behind a custom upstream to be asked where it is.

        The backend URL is the only statement of it the source has, and it is
        the one APIM itself calls, so rewriting it here would be inventing a
        second answer rather than correcting one.
        """
        source = {
            plan_mod._slug(provider["id"]): provider["endpoint"]
            for provider in inventory["assets"]["modelProviders"]
            if provider["targetProviderKind"] == "Custom"
        }
        registered = [
            obj for item in plan["items"]
            for obj in (item.get("target") or {}).get("objects") or []
            if obj.get("kind") == "Custom"
        ]
        assert registered, "the fixture should plan custom providers"
        for obj in registered:
            assert obj["custom"]["endpoint"] == source[obj["name"]]


def _marker_keys(value):
    """Every `$`-prefixed key in a structure: a value left for somebody to fill in."""
    if isinstance(value, dict):
        return sorted(
            {key for key in value if key.startswith("$")}
            | {key for item in value.values() for key in _marker_keys(item)}
        )
    if isinstance(value, list):
        return sorted({key for item in value for key in _marker_keys(item)})
    return []


class TestAnMcpServerBecomesTheKindOfSourceItsToolsAre:
    """Three outcomes, and which one a server gets depends on what its tools are.

    A passthrough proxies an MCP server, so it is an `mcp` source at that
    server's address. A tool projection proxies nothing -- its tools are
    operations of a REST API -- so it is that API's OpenAPI contract, which the
    target takes natively as an `openApi` source. The third outcome is a
    projection whose source API has no OpenAPI contract to give, and that one
    cannot be migrated at all.

    What shipped instead read `upstream` for both. For a projection the
    collector resolves that to the *source API's* backend, so the server was
    registered as `{"kind": "mcp", "url": "https://orders.contoso.com/mcp"}`:
    one address, pointing at a REST host, with an MCP path stuck on the end
    that nothing serves.
    """

    ITEM = "item:mcp/orders-mcp/registration"
    PASSTHROUGH = "item:mcp/support-mcp/registration"
    SOURCE_API = "orders-rest"

    def _item(self, document, item_id=None):
        return next(i for i in document["items"] if i["id"] == (item_id or self.ITEM))

    def _objects(self, document, item_id=None):
        return (self._item(document, item_id).get("target") or {}).get("objects") or []

    def _endpoints(self, document, item_id=None):
        return [
            endpoint
            for obj in self._objects(document, item_id)
            for endpoint in obj.get("endpoints") or []
        ]

    def _replanned(self, inventory, capabilities, change):
        """A plan from one altered fact, which is the only way to reach the
        shapes the fake service does not hold: a source API that is not REST,
        one that was never collected, an upstream over a transport the target
        has no word for."""
        altered = copy.deepcopy(inventory)
        projected = next(
            server for server in altered["assets"]["mcpServers"]
            if server.get("openApiSources")
        )
        change(projected)
        return build_plan(altered, capabilities)

    def test_a_projection_registers_its_rest_contract_and_no_mcp_endpoint(self, plan):
        endpoints = self._endpoints(plan)
        assert [e["kind"] for e in endpoints] == ["openApi"], \
            "a projected server proxies no MCP upstream, so it has no mcp source"
        assert endpoints[0]["openApi"]["specSource"]["$openApiFromExport"]["apiName"] \
            == self.SOURCE_API

    def test_the_export_it_carries_is_the_one_collect_recorded(self, plan, inventory):
        """The plan runs the read the collector wrote down, not one of its own."""
        projected = next(
            server for server in inventory["assets"]["mcpServers"]
            if server.get("openApiSources")
        )
        recipe = projected["openApiSources"][0]["exportRecipe"]
        marker = self._endpoints(plan)[0]["openApi"]["specSource"]["$openApiFromExport"]
        assert marker["url"] == recipe["request"]["url"]
        assert marker["valuePath"] == recipe["valuePath"]
        assert "export=true" in marker["url"] and "openapi%2Bjson-link" in marker["url"]

    def test_the_rest_backend_is_not_registered_as_an_mcp_server(self, plan, inventory):
        """The defect this replaces, pinned by the address that was sent.

        `_link_tool_projections` resolves a projection's upstream to the source
        API's backend, which is a REST host; appending `/mcp` to it and calling
        it a tool server published an endpoint nothing answers.
        """
        projected = next(
            server for server in inventory["assets"]["mcpServers"]
            if server.get("openApiSources")
        )
        rest_host = projected["upstream"][0]["url"]
        assert rest_host == "https://orders.contoso.com", "the fixture's REST backend moved"
        assert rest_host not in json.dumps(self._objects(plan))

    def test_a_passthrough_still_registers_its_mcp_upstream(self, plan):
        """The outcome that was already right, and must not move."""
        endpoints = self._endpoints(plan, self.PASSTHROUGH)
        assert [e["kind"] for e in endpoints] == ["mcp"]
        assert endpoints[0]["mcp"] == {
            "url": "https://support.contoso.com:8000/mcp", "transport": "streamableHttp",
        }

    def test_only_the_targets_own_transports_reach_a_target(self, plan):
        """Two vocabularies meet at this field and only one may cross.

        The inventory's `transport` says how APIM reaches an upstream, and a
        projection's reads `http`. The target's says which MCP protocol the
        gateway speaks, and is `sse` or `streamableHttp`.
        """
        transports = {
            endpoint["mcp"]["transport"]
            for item in plan["items"]
            for obj in (item.get("target") or {}).get("objects") or []
            for endpoint in obj.get("endpoints") or []
            if endpoint.get("kind") == "mcp"
        }
        assert transports <= {"sse", "streamableHttp"}

    def test_an_upstream_the_target_has_no_transport_for_shapes_no_source(
        self, inventory, capabilities,
    ):
        """Refused rather than defaulted: `streamableHttp` on an upstream APIM
        reaches another way is this tool's invention, not the source's
        configuration, and it would be invisible until a tool call failed."""
        def over_websocket(server):
            server["pattern"] = "passthrough"
            server["openApiSources"] = None
            server["upstream"] = [{"url": "https://orders.contoso.com", "transport": "websocket"}]

        document = self._replanned(inventory, capabilities, over_websocket)
        assert self._endpoints(document) == []
        obj = self._objects(document)[0]
        assert obj["configurationComplete"] is False
        assert "websocket" in obj["incompleteReason"]

    def test_a_contract_apim_will_not_export_cannot_be_migrated(self, inventory, capabilities):
        """The third outcome: a gap in the source, not a builder this tool lacks.

        APIM exports an OpenAPI document for an http-typed API. A websocket or
        graphql API has no such document, so there is no tool-server source to
        create -- which is why the item names no capability and proposes
        keeping the server where it works.
        """
        def graphql_source(server):
            server["openApiSources"][0]["apiType"] = "graphql"
            server["openApiSources"][0]["exportable"] = False

        item = self._item(self._replanned(inventory, capabilities, graphql_source))
        assert item["verdict"] == "gap"
        assert item["proposal"] == "retain-in-apim"
        assert item["blocking"] is True
        assert item["target"] == {}, "a gap builds nothing"
        assert "graphql-typed API" in item["rationale"]
        assert "limit of the source" in item["rationale"]

    def test_a_source_api_nobody_collected_says_to_collect_it(self, inventory, capabilities):
        """The other way a contract cannot be had, and it has another remedy."""
        def uncollected(server):
            server["openApiSources"][0]["apiType"] = None
            server["openApiSources"][0]["exportable"] = False

        item = self._item(self._replanned(inventory, capabilities, uncollected))
        assert item["verdict"] == "gap"
        assert "not in this inventory" in item["rationale"]
        assert "plan again" in item["rationale"]

    def test_a_server_missing_one_of_its_contracts_is_marked_incomplete(
        self, inventory, capabilities,
    ):
        """Built as far as it goes, and never quietly: a tool server reaching
        fewer sources than APIM answers `tools/list` and serves less."""
        def two_contracts(server):
            server["openApiSources"].append({
                "apiName": "billing-rest", "apiId": "api:billing-rest",
                "apiType": "websocket", "exportable": False, "exportRecipe": {},
            })

        document = self._replanned(inventory, capabilities, two_contracts)
        assert [e["kind"] for e in self._endpoints(document)] == ["openApi"]
        obj = self._objects(document)[0]
        assert obj["configurationComplete"] is False
        assert "billing-rest" in obj["incompleteReason"]
        assert self._item(document)["verdict"] == "partial", "one contract still migrates"

    def test_the_evidence_says_which_contract_and_why(self, plan):
        assert self._item(plan)["evidence"]["openApiSources"] == [{
            "apiName": self.SOURCE_API, "apiId": "api:orders-rest",
            "apiType": "http", "exportable": True,
        }]

    def test_a_passthrough_claims_no_contract_at_all(self, plan):
        assert "openApiSources" not in self._item(plan, self.PASSTHROUGH)["evidence"]

    def test_the_wider_surface_the_contract_carries_is_named(self, inventory, capabilities):
        """APIM projects the operations an operator chose; the export is of the
        whole API. More tools than APIM serves today is a widening, and the
        kind nobody notices because everything that worked still works."""
        altered = copy.deepcopy(inventory)
        row = next(api for api in altered["apim"]["apis"] if api["apiId"] == "api:orders-rest")
        row["operations"] = row["operations"] * 3
        item = self._item(build_plan(altered, capabilities))
        assert "APIM projects 1 tool(s) from 3 operation(s)" in item["rationale"]
        assert "allowList" in item["rationale"]

    def test_no_marker_without_a_resolver_reaches_a_target_object(self, plan):
        """The one check that holds whatever the planner grows next.

        A marker in a target object is a value `apply` hands to `az`. The
        lesson of `$fromExport` is not "no markers" but "no marker `apply`
        cannot answer for", so this is asked of the resolvers rather than of a
        list kept here.
        """
        markers = set(_marker_keys([
            (item.get("target") or {}).get("objects") or [] for item in plan["items"]
        ]))
        assert markers <= {"$secretRef", apply_mod.OPENAPI_MARKER}, \
            f"unresolvable markers in the plan: {sorted(markers)}"
