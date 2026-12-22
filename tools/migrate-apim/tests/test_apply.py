import copy
import json

import pytest

from migrate_apim.apply import (
    PHASE_FOR_CAPABILITY,
    ApplyError,
    CommandResult,
    Executor,
    PHASES,
    Target,
    new_journal,
    preflight,
    steps_for,
    unperformable_for,
)
from migrate_apim import summary
from migrate_apim.capability import CapabilityMap
from migrate_apim.collect import Collector, CollectOptions
from migrate_apim.plan import build_plan
from fake_arm import SERVICE, FakeArmClient

def _alias_key(obj):
    from migrate_apim.apply import _alias_name
    return _alias_name(obj)


TARGET = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-demo/providers/Microsoft.ApiManagement/aigateways/gw"


def options(**overrides):
    overrides.setdefault("cognitive_api_version", "2025-06-01")
    return CollectOptions(**overrides)


@pytest.fixture(scope="module")
def inventory():
    return Collector(FakeArmClient(), SERVICE, options()).run()


@pytest.fixture
def settled(inventory):
    plan = build_plan(copy.deepcopy(inventory), CapabilityMap.load(), target=TARGET)
    for item in plan["items"]:
        if item["status"] == "needs-decision":
            item["status"] = "adapted"
            item["decision"] = item["proposal"] or "accept"
    return plan


@pytest.fixture
def no_builder_for(monkeypatch):
    """Simulate a capability this tool has no builder for.

    Every capability the planner maps now has one, so the mechanism that
    reports unbuilt work -- by-hand phases, the closing block, the plan's
    `appliedByHand` -- has no natural instance left to exercise it. It still
    has to work for the next capability the target grows before this tool
    catches up.
    """
    from migrate_apim import apply as apply_mod

    def drop(*capability_ids):
        monkeypatch.setattr(
            apply_mod, "AUTHORED_HERE",
            frozenset(apply_mod.AUTHORED_HERE - set(capability_ids)),
        )
    return drop


class _Runner:
    """A canned az. Records every argv and serves scripted replies."""

    def __init__(self, reads=None, writes_ok=True):
        self.calls: list[list[str]] = []
        self.reads = reads if reads is not None else {}
        self.writes_ok = writes_ok

    def __call__(self, argv, _payload=None):
        self.calls.append(argv)
        verb = argv[2] if len(argv) > 2 else ""
        is_read = "show" in argv
        if is_read:
            key = argv[argv.index("-n") + 1] if "-n" in argv else verb
            value = self.reads.get(key)
            return CommandResult(0 if value else 1, json.dumps(value) if value else "")
        if "resource" in argv[:2]:
            return CommandResult(1, "")  # no name collision
        return CommandResult(0 if self.writes_ok else 1, "{}", "" if self.writes_ok else "boom")


class _Collides:
    """An az whose first read establishes nothing and whose create is refused.

    What a name already taken looks like from here. A control-plane read that
    could not be performed and one that found nothing both come back as a
    non-zero exit, so the step writes -- and the refusal it earns names the
    command, not the object that was there the whole time.
    """

    def __init__(self, present):
        self.present = present
        self.calls: list[list[str]] = []
        self.reads = 0

    def __call__(self, argv, _payload=None):
        self.calls.append(argv)
        if "show" in argv:
            self.reads += 1
            if self.reads == 1:
                return CommandResult(1, "", "the read could not be performed")
            return CommandResult(0, json.dumps(self.present))
        return CommandResult(1, "", "(Conflict) a model provider of that name already exists")


class _Gateway:
    """An az with one gateway, which exists once it has been created."""

    def __init__(self, present=False):
        self.present = present
        self.calls: list[list[str]] = []

    def __call__(self, argv, _payload=None):
        self.calls.append(argv)
        if "show" in argv:
            if not self.present:
                return CommandResult(1, "")
            return CommandResult(0, json.dumps({"name": "gw", "location": "West US 2"}))
        self.present = True
        return CommandResult(0, "{}")


class TestTarget:
    def test_a_gateway_id_parses(self):
        target = Target.parse(TARGET)
        assert (target.resource_group, target.name) == ("rg-demo", "gw")

    def test_a_legacy_service_id_is_refused(self):
        with pytest.raises(ApplyError, match="aigateways"):
            Target.parse("/subscriptions/s/resourceGroups/rg/providers/Microsoft.ApiManagement/service/x")


class TestPreflight:
    def test_a_plan_with_no_target_cannot_be_applied(self, inventory):
        plan = build_plan(inventory, CapabilityMap.load())
        codes = {f["code"] for f in preflight(plan, inventory) if f["blocking"]}
        assert "noTarget" in codes

    def test_unsettled_items_block(self, inventory):
        plan = build_plan(inventory, CapabilityMap.load(), target=TARGET)
        codes = {f["code"] for f in preflight(plan, inventory) if f["blocking"]}
        assert "unsettled" in codes

    def test_orphaned_decisions_block(self, inventory, settled):
        plan = copy.deepcopy(settled)
        plan["orphanedDecisions"] = [{"id": "item:x", "decision": "v", "note": "n"}]
        codes = {f["code"] for f in preflight(plan, inventory) if f["blocking"]}
        assert "orphanedDecisions" in codes

    def test_a_settled_plan_has_no_blocking_findings(self, inventory, settled):
        assert [f for f in preflight(settled, inventory) if f["blocking"]] == []

    def test_manual_prerequisites_are_raised_but_do_not_block(self, inventory, settled):
        notes = [f for f in preflight(settled, inventory) if not f["blocking"]]
        assert any(f["code"] == "prerequisites" for f in notes)

    @pytest.mark.parametrize("obj", [
        {"name": "master"},
        {"name": "MASTER"},
        {"name": "renamed", "replaces": {"subscriptionId": "subscription:master"}},
        {"name": "renamed", "replaces": {"subscriptionId": f"{SERVICE}/subscriptions/master"}},
    ])
    def test_old_plans_cannot_recreate_master(self, inventory, settled, obj):
        item = next(i for i in settled["items"] if i["capabilityId"] == "key.create")
        item["target"] = {"capability": "key.create", "objects": [obj]}
        findings = [f for f in preflight(settled, inventory) if f["blocking"]]
        assert any(f["code"] == "masterKey" for f in findings)
        assert "prereq:caller-rbac" in next(f["remedy"] for f in findings
                                          if f["code"] == "masterKey")

    def test_a_same_named_legacy_service_blocks(self, inventory, settled):
        def runner(argv, _payload=None):
            return CommandResult(0, json.dumps({"id": "/x", "type": "Microsoft.ApiManagement/service"}))

        codes = {f["code"] for f in preflight(settled, inventory, runner=runner) if f["blocking"]}
        assert "nameCollision" in codes

    def test_an_unretrievable_credential_blocks(self, inventory, settled):
        broken = copy.deepcopy(inventory)
        for entry in broken["secrets"]:
            entry["retrievable"] = False
        codes = {f["code"] for f in preflight(settled, broken) if f["blocking"]}
        assert "secretNotRetrievable" in codes


class TestPhases:
    @pytest.mark.parametrize("decision", ["entra-rbac", "gateway-key-per-consumer"])
    def test_master_only_keys_phase_completes_without_claiming_caller_cutover(
        self, inventory, settled, decision
    ):
        source = copy.deepcopy(inventory)
        source["apim"]["subscriptions"] = [
            s for s in source["apim"]["subscriptions"] if s["name"] == "master"
        ]
        item = next(i for i in settled["items"] if i["capabilityId"] == "key.create")
        item["decision"] = decision
        plan = build_plan(source, CapabilityMap.load(), previous=settled)
        next(i for i in plan["items"] if i["capabilityId"] == "key.create")["status"] = "adapted"
        runner = _Runner()
        journal = new_journal(plan)
        executor = Executor(plan, source, journal, runner=runner)
        assert executor.run_phase("keys") == []
        executor = Executor(plan, source, journal, runner=runner, execute=True)
        assert executor.run_phase("keys") == []
        assert executor.phase_complete("keys")
        assert journal["phases"]["keys"]["status"] == "complete"
        assert not runner.calls
        assert not [p for p in plan["prerequisites"] if p["id"] == "prereq:key-based-access"]
        assert "prereq:caller-rbac" not in journal["acknowledged"]
        closing = "\n".join(summary.render_verify(journal, plan))
        assert "prereq:caller-rbac" in closing
        assert "does not serve traffic" in closing

    def test_key_opt_in_stops_before_any_phase_write_until_owner_confirmation(
        self, inventory, settled
    ):
        key_item = next(i for i in settled["items"] if i["capabilityId"] == "key.create")
        key_item["target"] = {
            "capability": "key.create",
            "objects": [{"name": "team-a", "displayName": "Team A"}],
        }
        settled["items"].insert(0, {
            "id": "item:telemetry/test", "status": "adapted", "capabilityId": "telemetry.create",
            "target": {"objects": [{"name": "telemetry", "kind": "ApplicationInsights",
                                    "settings": {"connectionString": "InstrumentationKey=00000000"}}]},
        })
        journal = new_journal(settled)
        runner = _Runner()
        executor = Executor(settled, inventory, journal, runner=runner, execute=True,
                            skip_rehearsal=True)
        with pytest.raises(ApplyError, match="prereq:key-based-access"):
            executor.run_phase("keys")
        assert not runner.calls
        assert not journal["steps"]
        assert not executor.phase_complete("keys")
        assert "keys" not in journal.get("phases", {})

    def test_key_access_acknowledgement_unblocks_normal_execution_not_runtime_verification(
        self, inventory, settled
    ):
        key_item = next(i for i in settled["items"] if i["capabilityId"] == "key.create")
        key_item["target"] = {
            "capability": "key.create",
            "objects": [{"name": "team-a", "displayName": "Team A"}],
        }
        journal = new_journal(settled)
        runner = _Runner(reads={"team-a": {"name": "team-a", "displayName": "Team A"}})
        executor = Executor(settled, inventory, journal, runner=runner)
        executor.run_phase("keys")
        journal["acknowledged"] = ["prereq:key-based-access"]
        executor = Executor(settled, inventory, journal, runner=runner, execute=True)
        executor.run_phase("keys")
        assert executor.phase_complete("keys")
        assert journal["phases"]["keys"]["status"] == "complete"
        note = next(f for f in preflight(settled, inventory, journal=journal)
                    if f["code"] == "keyAccessUnverified")
        assert "cannot detect" in note["message"]
        assert not note["blocking"]
        assert "prereq:caller-rbac" not in journal["acknowledged"]

    def test_steps_come_out_in_dependency_order(self, settled):
        phases = [step.phase for step in steps_for(settled)]
        assert phases == sorted(phases, key=PHASES.index)

    def test_the_gateway_comes_before_everything(self, settled):
        steps = steps_for(settled)
        assert steps[0].phase == "gateway"

    def test_only_settled_items_become_steps(self, inventory):
        plan = build_plan(inventory, CapabilityMap.load(), target=TARGET)
        assert all(
            next(i for i in plan["items"] if i["id"] == step.item_id)["status"] in {"ready", "adapted"}
            for step in steps_for(plan)
        )

    def test_next_phase_skips_phases_whose_steps_are_verified(self, inventory, settled):
        journal = new_journal(settled)
        gateway_steps = [s for s in steps_for(settled) if s.phase == "gateway"]
        journal["steps"] = [{"itemId": s.item_id, "status": "verified"} for s in gateway_steps]
        executor = Executor(settled, inventory, journal, runner=_Runner())
        assert executor.next_phase() == "identity"

    def test_a_phase_marked_complete_without_verified_steps_is_not_believed(self, inventory, settled):
        # Regression: a rehearsal wrote status complete, and the execute pass then
        # skipped the phase and built on a gateway that was never created.
        journal = new_journal(settled)
        journal["phases"] = {"gateway": {"status": "complete"}}
        executor = Executor(settled, inventory, journal, runner=_Runner())
        assert executor.next_phase() == "gateway"

    def test_a_gateway_whose_providers_use_an_identity_gets_one(self, settled):
        # Regression: nothing emitted identity.assign, so the identity phase was
        # always empty and Foundry providers were configured against a principal
        # that did not exist.
        identity = [s for s in steps_for(settled) if s.capability_id == "identity.assign"]
        assert identity, "no identity step for providers that authenticate as one"
        assert identity[0].phase == "identity"

    def test_the_identity_is_assigned_before_any_provider(self, settled):
        phases = [step.phase for step in steps_for(settled)]
        assert phases.index("identity") < phases.index("providers")


class TestRehearsal:
    def test_a_rehearsal_writes_nothing(self, inventory, settled):
        runner = _Runner()
        executor = Executor(settled, inventory, new_journal(settled), runner=runner)
        executor.run_phase("providers")
        assert all("create" not in argv or "show" in argv for argv in runner.calls)

    def test_a_rehearsal_reports_the_command_it_would_run(self, inventory, settled):
        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        [step] = [s for s in executor.run_phase("gateway") if s.capability_id == "gateway.create"]
        assert step.status == "planned"
        assert "aigateway" in step.argv and "create" in step.argv

    def test_a_credential_never_appears_in_a_recorded_argv(self, inventory, settled):
        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        for phase in ("providers", "toolServers"):
            for step in executor.run_phase(phase):
                assert not any(part.startswith("@/tmp") for part in step.argv)
                assert "@<tempfile>" in step.argv or all("@" not in p for p in step.argv)

    def test_a_file_argument_is_redacted_whatever_the_platform_spells_it(self):
        """The test used to be `@/...`, which is a path shape and not a fact.

        `tempfile.mkstemp` returns `C:\\Users\\...\\tmpX.json` on Windows, so the
        argument reads `@C:\\...`, nothing matched, and the real path went into
        journal.json and into every rehearsed command the operator reviews --
        while the check that was meant to prevent it reported nothing to do.
        The two tests that caught it ran green on POSIX and red nowhere else.
        """
        from migrate_apim.apply import _redact

        for path in (r"C:\Users\ops\AppData\Local\Temp\tmp8f2a.json",
                     "/tmp/tmp8f2a.json"):
            assert _redact(["az", "--foundry", f"@{path}"], [path]) == [
                "az", "--foundry", "@<tempfile>",
            ]

    def test_an_at_argument_this_run_did_not_write_is_left_alone(self):
        """Asking what the build wrote cannot over-reach the way a shape can.

        The builder hands back the paths it created beside the argv, so an
        argument that merely begins with `@` is not one of them.
        """
        from migrate_apim.apply import _redact

        argv = ["az", "--display-name", "@contoso", "--foundry", "@/tmp/written.json"]
        assert _redact(argv, ["/tmp/written.json"]) == [
            "az", "--display-name", "@contoso", "--foundry", "@<tempfile>",
        ]


class TestExecution:
    def test_an_object_already_in_the_desired_state_is_not_written(self, inventory, settled):
        # Read before write is what makes a re-run safe after an ambiguous failure.
        runner = _Runner(reads={"gw": {"name": "gw", "location": "West US 2"}})
        executor = Executor(settled, inventory, new_journal(settled), runner=runner, execute=True,
                            skip_rehearsal=True)
        [step] = [s for s in executor.run_phase("gateway") if s.capability_id == "gateway.create"]
        assert step.status == "verified"
        assert not any("create" in argv for argv in runner.calls)

    def test_a_write_that_cannot_be_read_back_is_unknown_not_successful(self, inventory, settled):
        runner = _Runner(reads={})  # every read fails
        executor = Executor(settled, inventory, new_journal(settled), runner=runner, execute=True,
                            skip_rehearsal=True)
        [step] = [s for s in executor.run_phase("gateway") if s.capability_id == "gateway.create"]
        assert step.status == "mutationUnknown"
        assert "could not be read back" in step.detail

    def test_a_failed_write_stops_the_phase(self, inventory, settled):
        runner = _Runner(writes_ok=False)
        journal = new_journal(settled)
        executor = Executor(settled, inventory, journal, runner=runner, execute=True,
                            skip_rehearsal=True)
        executor.run_phase("providers")
        assert journal["phases"]["providers"]["status"] == "stopped"

    def test_an_item_with_several_objects_runs_all_of_them(self, inventory, settled):
        # An API with two models publishes two aliases; running only the first
        # would quietly under-provision.
        multi = [s for s in steps_for(settled) if len(s.objects) > 1]
        assert multi, "fixture no longer has a multi-object item"
        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        step = executor.run_step(multi[0])
        assert step.detail.startswith(f"{len(multi[0].objects)}/{len(multi[0].objects)} objects")


class TestJournal:
    def test_a_verified_step_is_not_repeated(self, inventory, settled):
        journal = new_journal(settled)
        steps = steps_for(settled)
        journal["steps"].append({"itemId": steps[0].item_id, "status": "verified", "detail": ""})
        runner = _Runner()
        executor = Executor(settled, inventory, journal, runner=runner, execute=True)
        step = executor.run_step(steps[0])
        assert step.status == "verified"
        assert runner.calls == []

    def test_the_journal_records_every_attempt(self, inventory, settled):
        journal = new_journal(settled)
        executor = Executor(settled, inventory, journal, runner=_Runner(), execute=True,
                            skip_rehearsal=True)
        executor.run_phase("providers")
        assert journal["steps"]
        assert all("at" in entry for entry in journal["steps"])

    def test_the_journal_names_the_source_it_came_from(self, settled):
        journal = new_journal(settled)
        assert journal["source"] == settled["source"]["resourceId"]
        assert journal["target"] == TARGET


class TestRehearsalLeavesNoState:
    """A rehearsal makes no history, so it cannot be mistaken for work done."""

    def test_a_rehearsal_records_no_phase_status(self, inventory, settled):
        journal = new_journal(settled)
        Executor(settled, inventory, journal, runner=_Runner()).run_phase("gateway")
        assert journal.get("phases") in (None, {})

    def test_a_rehearsal_records_no_steps(self, inventory, settled):
        journal = new_journal(settled)
        Executor(settled, inventory, journal, runner=_Runner()).run_phase("gateway")
        assert journal["steps"] == []

    def test_a_rehearsal_does_not_advance_the_next_phase(self, inventory, settled):
        journal = new_journal(settled)
        executor = Executor(settled, inventory, journal, runner=_Runner())
        first = executor.next_phase()
        executor.run_phase(first)
        assert executor.next_phase() == first

    def test_a_rehearsal_is_recorded_as_having_happened(self, inventory, settled):
        journal = new_journal(settled)
        executor = Executor(settled, inventory, journal, runner=_Runner())
        executor.run_phase("gateway")
        assert "gateway" in journal["rehearsals"]
        assert executor.rehearsed("gateway")

    def test_executing_an_unrehearsed_phase_is_refused(self, inventory, settled):
        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner(), execute=True)
        with pytest.raises(ApplyError, match="has not been rehearsed"):
            executor.run_phase("gateway")

    def test_rehearsing_first_allows_the_execute_pass(self, inventory, settled):
        journal = new_journal(settled)
        Executor(settled, inventory, journal, runner=_Runner()).run_phase("gateway")
        runner = _Runner(reads={"gw": {"name": "gw", "location": "West US 2"}})
        executor = Executor(settled, inventory, journal, runner=runner, execute=True)
        [step] = executor.run_phase("gateway")
        assert step.status == "verified"


class TestEveryWriteCanBeChecked:
    """A capability the tool can write but not read back blocks a phase forever,
    because completeness is derived from what has been confirmed."""

    def test_every_builder_has_a_reader(self):
        from migrate_apim.apply import _BUILDERS, _READERS

        missing = sorted(set(_BUILDERS) - set(_READERS))
        assert missing == [], f"no read-back for: {', '.join(missing)}"

    def test_the_identity_read_shape_matches_what_is_planned(self):
        from migrate_apim.apply import _DESIRED, _subset

        desired = _DESIRED["identity.assign"](None, {"systemAssigned": True, "userAssigned": None})
        observed = {"principalId": "p", "tenantId": "t", "type": "SystemAssigned"}
        # The planned object and the read are different shapes; comparing them
        # directly never matched, so the step could never be verified.
        assert _subset(desired, observed)

    def test_reusing_a_user_assigned_identity_expects_that_type(self):
        from migrate_apim.apply import _DESIRED, _subset

        desired = _DESIRED["identity.assign"](None, {"decision": "reuse:/subscriptions/s/uami/one"})
        assert _subset(desired, {"type": "UserAssigned"})
        assert not _subset(desired, {"type": "SystemAssigned"})

    def test_an_unreadable_capability_does_not_block_the_run(self, inventory, settled):
        import migrate_apim.apply as mod

        reader = mod._READERS.pop("identity.assign")
        try:
            journal = new_journal(settled)
            Executor(settled, inventory, journal, runner=_Runner()).run_phase("identity")
            executor = Executor(settled, inventory, journal, runner=_Runner(), execute=True)
            [step] = executor.run_phase("identity")
            assert step.status == "unverified"
            assert "cannot read it back" in step.detail
            # It still counts as done, or the run would never move past it.
            assert executor.phase_complete("identity")
        finally:
            mod._READERS["identity.assign"] = reader


class TestWriteOnlyFields:
    """The control plane takes a credential on write and never returns it, so
    comparing one against a read-back can only ever fail."""

    def test_a_secret_placeholder_is_not_compared(self):
        from migrate_apim.apply import _subset

        desired = {"authentication": {"kind": "ApiKey", "apiKey": {
            "headerName": "Authorization", "value": {"$secretRef": "secret:namedValue/k"}}}}
        observed = {"authentication": {"kind": "ApiKey", "apiKey": {"headerName": "Authorization"}}}
        assert _subset(desired, observed)

    def test_the_fields_around_it_are_still_compared(self):
        from migrate_apim.apply import _subset

        desired = {"apiKey": {"headerName": "Authorization", "value": {"$secretRef": "x"}}}
        assert not _subset(desired, {"apiKey": {"headerName": "api-key"}})

    def test_a_rehearsal_placeholder_is_also_write_only(self):
        from migrate_apim.apply import write_only

        assert write_only("<resolved at apply time>")
        assert write_only({"$secretRef": "secret:namedValue/k"})
        assert not write_only({"headerName": "Authorization"})

    def test_an_api_key_provider_verifies_against_a_real_read_back(self, inventory, settled):
        observed = {
            "name": "meta-ai-openai-endpoint",
            "displayName": "meta-ai-openai-endpoint",
            "properties": {"kind": "Custom", "custom": {
                "endpoint": "https://api.meta.ai",
                "authentication": {"kind": "ApiKey", "apiKey": {"headerName": "Authorization"}}}},
        }
        runner = _Runner(reads={"meta-ai-openai-endpoint": observed})
        executor = Executor(settled, inventory, new_journal(settled), runner=runner,
                            execute=True, skip_rehearsal=True)
        # No ARM client: a step satisfied by the read must never need a credential.
        step = executor.run_step(
            next(s for s in steps_for(settled) if "meta-ai" in s.item_id
                 and s.capability_id == "provider.create")
        )
        # Every readable field matched; the credential is simply not readable.
        assert step.status == "verified"
        assert "write-only" in step.detail


class TestCredentialsAreReadLate:
    def test_a_step_already_in_the_desired_state_reads_no_credential(self, inventory, settled):
        # Building resolves credentials, so building before reading would fetch a
        # secret for a step that needs no write -- the commonest case on a re-run.
        observed = {
            "name": "meta-ai-openai-endpoint",
            "displayName": "meta-ai-openai-endpoint",
            "properties": {"kind": "Custom", "custom": {
                "endpoint": "https://api.meta.ai",
                "authentication": {"kind": "ApiKey", "apiKey": {"headerName": "Authorization"}}}},
        }
        executor = Executor(settled, inventory, new_journal(settled),
                            runner=_Runner(reads={"meta-ai-openai-endpoint": observed}),
                            execute=True, skip_rehearsal=True, arm_client=None)
        step = executor.run_step(
            next(s for s in steps_for(settled)
                 if "meta-ai" in s.item_id and s.capability_id == "provider.create")
        )
        assert step.status == "verified"


class TestVerificationIsRealNotNominal:
    """Audit of one defect family: the tool asserting or demanding something it
    cannot substantiate. These are the occurrences a review turned up."""

    def test_lists_compare_contents_not_lengths(self):
        from migrate_apim.apply import _subset

        # An alias pointing at a different model used to verify cleanly, because
        # list comparison only checked length.
        assert not _subset(
            {"backendModels": [{"resourceId": "/correct"}]},
            {"backendModels": [{"resourceId": "/different"}]},
        )
        assert _subset(
            {"backendModels": [{"resourceId": "/correct"}]},
            {"backendModels": [{"resourceId": "/correct", "weight": 100}]},
        )

    def test_a_wanted_element_may_match_any_observed_one(self):
        from migrate_apim.apply import _subset

        assert _subset({"endpoints": [{"kind": "mcp"}]},
                       {"endpoints": [{"kind": "openApi"}, {"kind": "mcp"}]})

    def test_two_wanted_elements_need_two_distinct_matches(self):
        from migrate_apim.apply import _subset

        assert not _subset({"e": [{"k": "a"}, {"k": "a"}]}, {"e": [{"k": "a"}]})

    def test_a_recorded_verification_belongs_to_what_it_verified(self, inventory, settled):
        journal = new_journal(settled)
        step = steps_for(settled)[0]
        journal["steps"].append({
            "itemId": step.item_id, "status": "verified", "detail": "",
            "objectsDigest": "sha256:somethingelse",
        })
        runner = _Runner()
        executor = Executor(settled, inventory, journal, runner=runner, execute=True,
                            skip_rehearsal=True)
        again = executor.run_step(step)
        # The item kept its id but asks for something else now, so the old
        # verification proves nothing about it.
        assert again.status != "verified" or runner.calls

    def test_work_the_tool_cannot_perform_is_reported_not_silently_dropped(
        self, inventory, settled, no_builder_for
    ):
        no_builder_for("provider.create")
        codes = {f["code"] for f in preflight(settled, inventory)}
        assert "notExecutable" in codes
        # And it does not become a step that fails later.
        assert not [s for s in steps_for(settled) if s.capability_id == "provider.create"]

    def test_a_step_referencing_an_uncreated_provider_blocks(self, inventory, settled):
        import copy

        broken = copy.deepcopy(settled)
        for item in broken["items"]:
            for obj in (item.get("target") or {}).get("objects") or []:
                if obj.get("providerName"):
                    obj["providerName"] = "a-provider-nothing-creates"
        codes = {f["code"] for f in preflight(broken, inventory) if f["blocking"]}
        assert "danglingProvider" in codes

    def test_the_name_collision_check_actually_runs_from_the_cli(self):
        import inspect

        from migrate_apim import cli

        # It is gated on a runner being supplied; the CLI once called preflight
        # without one, so a documented blocking check silently never happened.
        source = inspect.getsource(cli._apply)
        assert "preflight(plan, inventory, runner=" in source


class TestFieldsAReadCannotCarry:
    """Verification establishes what a read returns, and says what it skipped.

    `model create` accepts --api-format and `model show` never returns it. Held
    against the read-back, a correctly created model fails to match its own
    plan, and the phase reports a migration that in fact worked as broken.
    """

    def _model_step(self, settled, inventory, reads):
        runner = _Runner(reads=reads)
        executor = Executor(settled, inventory, new_journal(settled), runner=runner,
                            execute=True, skip_rehearsal=True)
        steps = [s for s in executor.run_phase("models") if s.capability_id == "model.create"]
        assert steps, "the fixture should plan at least one model"
        return steps

    def test_a_model_verifies_without_its_api_format_coming_back(self, settled, inventory):
        obj = next(
            o
            for item in settled["items"] if item.get("capabilityId") == "model.create"
            for o in (item.get("target") or {}).get("objects") or []
        )
        # Exactly what a live gateway returns: no apiFormat anywhere in it.
        read_back = {
            "name": obj["name"],
            "properties": {
                "deployment": obj["deploymentConfig"],
                "supportedEndpoints": obj["supportedEndpoints"],
                "providerKind": "Custom",
            },
        }
        steps = self._model_step(settled, inventory, {obj["name"]: read_back})
        step = next(s for s in steps if s.objects and s.objects[0]["name"] == obj["name"])
        assert step.status == "verified", step.detail
        assert "apiFormat is not returned by a read" in step.detail

    def test_a_field_the_read_does_carry_is_still_compared(self, settled, inventory):
        obj = next(
            o
            for item in settled["items"] if item.get("capabilityId") == "model.create"
            for o in (item.get("target") or {}).get("objects") or []
        )
        wrong = {
            "name": obj["name"],
            "properties": {
                "deployment": obj["deploymentConfig"],
                "supportedEndpoints": ["/openai/v1/completely-different"],
                "providerKind": "Custom",
            },
        }
        steps = self._model_step(settled, inventory, {obj["name"]: wrong})
        step = next(s for s in steps if s.objects and s.objects[0]["name"] == obj["name"])
        # `conflict` and not `failed`, because nothing was written: a model of
        # that name is registered on another route, which is a divergence for a
        # person to settle rather than a create to send again.
        assert step.status == "conflict"


class TestPlannerGapsStopPreflight:
    def test_a_gap_blocks_before_anything_is_written(self, settled, inventory):
        settled["plannerGaps"] = [{"id": "item:model/x/models", "gap": "names no models"}]
        findings = preflight(settled, inventory, runner=_Runner())
        gap = next(f for f in findings if f["code"] == "plannerGap")
        assert gap["blocking"] is True


class TestIncompleteObjectsStopPreflight:
    """`plan` marks an object it cannot fully configure and records why.

    Nothing read that back, so a condition the planner had already detected and
    explained surfaced as a step failing mid-phase, under whatever cause the
    builder guessed at.
    """

    REASON = ("No model registration in this plan falls under api 'aoai-api', so there is "
              "nothing to carry the policy.")

    def _stranded(self, settled, *, reason=REASON):
        """A policy object the plan says it cannot build, as `plan` shapes one."""
        broken = copy.deepcopy(settled)
        item = next(i for i in broken["items"] if i.get("capabilityId") == "model.policy")
        obj = item["target"]["objects"][0]
        obj.pop("modelName", None)
        obj.pop("providerName", None)
        obj["configurationComplete"] = False
        obj.pop("incompleteReason", None)
        if reason:
            obj["incompleteReason"] = reason
        return broken, item

    def test_an_object_the_plan_cannot_build_blocks_before_the_first_write(
        self, settled, inventory
    ):
        broken, _ = self._stranded(settled)
        findings = preflight(broken, inventory, runner=_Runner())
        incomplete = next(f for f in findings if f["code"] == "incompleteObject")
        assert incomplete["blocking"] is True

    def test_the_finding_carries_the_planners_reason_and_where_to_read_the_source(
        self, settled, inventory
    ):
        broken, item = self._stranded(settled)
        policy_id = item["target"]["objects"][0]["fullConfigurationAt"]["policyId"]
        [incomplete] = [f for f in preflight(broken, inventory) if f["code"] == "incompleteObject"]
        assert self.REASON in incomplete["message"]
        assert item["id"] in incomplete["message"]
        assert policy_id in incomplete["message"]

    def test_an_object_marked_incomplete_without_a_reason_says_so_rather_than_quoting_nothing(
        self, settled, inventory
    ):
        broken, item = self._stranded(settled, reason=None)
        [incomplete] = [f for f in preflight(broken, inventory) if f["code"] == "incompleteObject"]
        assert item["id"] in incomplete["message"]
        assert "said no more" in incomplete["message"]

    def test_objects_that_carry_no_completeness_flag_are_not_called_incomplete(
        self, settled, inventory
    ):
        # Most objects never carry the field. Reading its absence as a false
        # would raise the finding on every plan, which is the same as never.
        codes = {f["code"] for f in preflight(settled, inventory)}
        assert "incompleteObject" not in codes

    def test_only_the_first_few_are_listed_and_the_rest_are_counted(self, settled, inventory):
        broken = copy.deepcopy(settled)
        for item in broken["items"]:
            for obj in (item.get("target") or {}).get("objects") or []:
                obj["configurationComplete"] = False
        [incomplete] = [f for f in preflight(broken, inventory) if f["code"] == "incompleteObject"]
        assert incomplete["message"].endswith("...")

    def test_an_incomplete_object_no_phase_will_run_does_not_stop_the_migration(
        self, settled, inventory, no_builder_for
    ):
        # The item becomes no step, so nothing it holds can fail mid-phase, and
        # blocking here would stop a whole migration over work the operator was
        # going to apply by hand anyway. notExecutable already names it.
        broken, _ = self._stranded(settled)
        no_builder_for("model.policy")
        codes = {f["code"] for f in preflight(broken, inventory)}
        assert "incompleteObject" not in codes
        assert "notExecutable" in codes

    def test_the_fields_apply_blocks_on_are_declared_in_the_plan_schema(self, settled):
        # A cross-module contract nothing declared is how these three came to be
        # written by the planner and read by nobody for as long as they were.
        from migrate_apim.cli import validate_document

        broken, item = self._stranded(settled)
        assert validate_document(broken) == []
        item["target"]["objects"][0]["configurationComplete"] = "no"
        assert validate_document(broken) != []

    def test_left_to_run_such_an_object_fails_its_step_under_a_borrowed_reason(
        self, settled, inventory
    ):
        # What preflight now gets in front of. The step fails -- and a failed
        # step stops its phase -- reporting whatever the builder could work out,
        # while the explanation sits unread on the object a few lines away.
        broken, _ = self._stranded(settled)
        executor = Executor(broken, inventory, new_journal(broken), runner=_Runner(),
                            execute=True, skip_rehearsal=True)
        step = next(s for s in steps_for(broken) if s.capability_id == "model.policy")
        executor.run_step(step)
        assert step.status == "failed"
        assert self.REASON not in step.detail


class TestAliasVerification:
    """An alias read back reports a different shape from the one it was sent."""

    def _alias_objs(self, settled):
        return [
            o
            for item in settled["items"] if item.get("capabilityId") == "alias.create"
            for o in (item.get("target") or {}).get("objects") or []
            if o.get("routingName")
        ]

    def _alias_obj(self, settled):
        return self._alias_objs(settled)[0]

    def _reads(self, settled, resource_id):
        """A read-back for every alias the phase will touch."""
        return {
            _alias_key(o): {
                "name": _alias_key(o),
                "properties": {
                    "aliasName": o["routingName"],
                    # One per backend the alias fronts: a pooled alias carries
                    # several, and a read showing fewer must not verify.
                    "backendModels": [{"resourceId": resource_id}
                                      for _ in o.get("backendModels") or [{}]],
                    "supportedEndpoints": o.get("supportedEndpoints") or [],
                    "gatewayEndpoints": [{"api": "v1/messages"}],
                    "selectionOrder": ["priority"],
                },
            }
            for o in self._alias_objs(settled)
        }

    def test_an_alias_verifies_against_the_shape_a_read_returns(self, settled, inventory):
        obj = self._alias_obj(settled)
        # Exactly what a live gateway returns: an id and nothing else.
        model_id = "/subscriptions/s/resourceGroups/rg/providers/Microsoft.ApiManagement/aigateways/gw/workspaces/default/modelProviders/p/models/m"
        runner = _Runner(reads=self._reads(settled, model_id))
        executor = Executor(settled, inventory, new_journal(settled), runner=runner,
                            execute=True, skip_rehearsal=True)
        executor._model_resource_id = lambda *_a, **_k: model_id

        steps = [s for s in executor.run_phase("aliases") if s.capability_id == "alias.create"]
        step = next(s for s in steps if s.objects and s.objects[0].get("routingName") == obj["routingName"])
        assert step.status == "verified", step.detail

    def test_an_alias_pointing_at_another_model_does_not_verify(self, settled, inventory):
        obj = self._alias_obj(settled)
        runner = _Runner(reads=self._reads(settled, "/subscriptions/s/.../models/somebody-else"))
        executor = Executor(settled, inventory, new_journal(settled), runner=runner,
                            execute=True, skip_rehearsal=True)
        executor._model_resource_id = lambda *_a, **_k: "/subscriptions/s/.../models/the-right-one"

        steps = [s for s in executor.run_phase("aliases") if s.capability_id == "alias.create"]
        step = next(s for s in steps if s.objects and s.objects[0].get("routingName") == obj["routingName"])
        assert step.status == "failed"

    def test_an_unresolvable_backend_cannot_verify_silently(self, settled, inventory):
        # A shorter desired list would compare clean against anything.
        from migrate_apim.apply import _alias_desired

        class _NoModels:
            def _model_resource_id(self, *_a, **_k):
                return None

        desired = _alias_desired(_NoModels(), self._alias_obj(settled))
        assert desired["backendModels"]
        assert "unresolved" in desired["backendModels"][0]["resourceId"]


class TestConditionalAlias:
    CONDITION = "@cel('x-workload' in request.headers && request.headers['x-workload'][0] == 'A,B')"

    @pytest.fixture
    def plan(self):
        return {"target": {"resourceId": TARGET,
                           "capabilities": {"cliVersion": "1.0.0b36"}}, "items": [{
            "id": "aliases", "status": "ready", "capabilityId": "alias.create",
            "target": {"objects": [{
                "routingName": "chat", "backendModels": [
                    {"resourceId": "/models/east", "when": self.CONDITION},
                    {"resourceId": "/models/west", "priority": 1},
                ],
            }]},
        }]}

    def test_shorthand_keeps_cel_in_a_single_escaped_argument(self, plan, monkeypatch):
        from migrate_apim import apply as mod

        monkeypatch.setattr(mod, "az_executable", lambda: "/path/to/az")
        executor = Executor(plan, {}, new_journal(plan), runner=_Runner())
        [step] = executor.run_phase("aliases")
        [argv] = step.commands
        assert argv[argv.index("--backend-model") + 1] == (
            "{resource-id:/models/east,priority:0,weight:100,"
            "when:'@cel('/x-workload'/ in request.headers && request.headers['/x-workload'/][0] == '/A,B'/)'}"
        )
        assert argv[argv.index("--backend-model") + 3] == "{resource-id:/models/west,priority:1,weight:100}"

    def test_batch_cli_uses_json_without_interpreting_cel_metacharacters(self, plan, monkeypatch):
        from migrate_apim import apply as mod

        monkeypatch.setattr(mod, "az_executable", lambda: "az.cmd")
        executor = Executor(plan, {}, new_journal(plan), runner=_Runner())
        [step] = executor.run_phase("aliases")
        [argv] = step.commands
        assert "--backend-models" in argv and "--backend-model" not in argv
        [payloads] = step.payloads
        assert payloads["--backend-models"] == [
            {"resourceId": "/models/east", "priority": 0, "weight": 100, "when": self.CONDITION},
            {"resourceId": "/models/west", "priority": 1, "weight": 100},
        ]

    def test_readback_compares_condition_case_and_normalizes_missing_or_null(self, plan):
        from migrate_apim.apply import _alias_desired, _matches

        executor = Executor(plan, {}, new_journal(plan), runner=_Runner())
        [step] = steps_for(plan)
        desired = _alias_desired(executor, step.objects[0])
        backend = {"resourceId": "/models/east", "when": self.CONDITION[5:-1]}
        fallback = {"resourceId": "/models/west"}
        read = {"properties": {"aliasName": "chat", "supportedEndpoints": [],
                               "backendModels": [fallback, backend]}}
        assert _matches(desired, read)
        fallback["when"] = None
        assert _matches(desired, read)
        fallback["when"] = "@cel(false)"
        assert not _matches(desired, read)
        fallback["when"] = None
        backend["when"] = self.CONDITION.replace("'A,B'", "'a,b'")
        assert not _matches(desired, read)
        backend.pop("when")
        assert not _matches(desired, read)

    @pytest.mark.parametrize(("version", "blocked"), [
        ("1.0.0b35", True), ("1.0.0b36", False), ("1.0.0b37", True), ("", True),
    ])
    def test_preflight_checks_installed_cli_before_writes(self, plan, version, blocked):
        def runner(argv, _payload):
            if argv[:3] == ["az", "extension", "show"]:
                return CommandResult(0, version)
            return CommandResult(1, "")

        findings = preflight(plan, {}, runner=runner)
        assert any(f["blocking"] and f["code"] == "aliasConditionCli" for f in findings) == blocked


class TestRehearsalShowsEveryCommand:
    """The rehearsal is the gate a phase is approved from, so it hides nothing."""

    def test_a_multi_object_step_shows_one_command_per_object(self, settled, inventory):
        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        multi = [
            s for s in executor.run_phase("aliases")
            if len(s.objects) > 1 and s.capability_id == "alias.create"
        ]
        assert multi, "the fixture should batch several aliases under one item"
        for step in multi:
            assert len(step.commands) == len(step.objects), step.item_id

    def test_the_journal_records_them_all(self, settled, inventory):
        journal = new_journal(settled)
        executor = Executor(settled, inventory, journal, runner=_Runner(), execute=True,
                            skip_rehearsal=True)
        steps = executor.run_phase("models")
        recorded = {s["itemId"]: s for s in journal["steps"]}
        for step in steps:
            if step.item_id in recorded and step.commands:
                assert len(recorded[step.item_id]["commands"]) == len(step.commands)


class _Vault:
    """An ARM that hands back a real credential, the way `--execute` gets one."""

    def __init__(self, value):
        self.value = value

    def request(self, _method, _url, **_kwargs):
        from migrate_apim.arm import ArmResponse

        return ArmResponse(200, {"value": self.value}, "")


class TestTheRehearsedCommandCanBePasted:
    """A printed command an operator cannot run is not the command they approved.

    Every argv here is executed as a list and never through a shell, so these
    are display defects only -- and the display is the whole review surface.
    """

    def _rehearse(self, settled, inventory, phase, capability):
        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        steps = [s for s in executor.run_phase(phase) if s.capability_id == capability]
        assert steps
        return [pair for step in steps for pair in step.rehearsal()]

    def test_an_argument_with_a_space_is_quoted(self, settled, inventory):
        # `--location Sweden Central` is two words when pasted, and `az` reads
        # the second as a stray positional argument.
        [(argv, _)] = self._rehearse(settled, inventory, "gateway", "gateway.create")
        line = summary.quoted(argv)
        assert "--location 'West US 2'" in line

    def test_the_line_splits_back_into_the_argv_it_came_from(self, settled, inventory):
        import shlex

        for argv, _ in self._rehearse(settled, inventory, "gateway", "gateway.create"):
            assert shlex.split(summary.quoted(argv)) == argv

    def test_an_ordinary_word_is_left_alone(self, settled, inventory):
        # Quoting everything would wrap a whole command in punctuation nobody
        # reads past, so the common case has to stay bare.
        [(argv, _)] = self._rehearse(settled, inventory, "gateway", "gateway.create")
        line = summary.quoted(argv)
        assert line.startswith("az aigateway create --subscription ")
        assert "'az'" not in line and "'--subscription'" not in line

    def test_the_backend_model_shorthand_is_quoted(self, settled, inventory):
        # `{resource-id:...,priority:0,weight:100}` is brace expansion: bash
        # turns one argument into three before `az` sees any of them.
        lines = [summary.quoted(argv)
                 for argv, _ in self._rehearse(settled, inventory, "aliases", "alias.create")]
        assert any("--backend-model '{resource-id:" in line for line in lines)


class TestTheRehearsedCommandShowsItsPayload:
    """A `@file` argument hides the fields the step is being approved for.

    The provider endpoint that kept APIM's `/openai` suffix -- and would have
    404'd every inference call -- sat behind one of these through a whole
    rehearsal, and was found by reading this tool's source instead.
    """

    def _provider(self, settled, inventory, name):
        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        step = next(s for s in executor.run_phase("providers")
                    if s.capability_id == "provider.create" and name in s.item_id)
        [(argv, payloads)] = step.rehearsal()
        return argv, payloads

    def test_the_endpoint_behind_a_file_argument_is_printed(self, settled, inventory):
        argv, payloads = self._provider(settled, inventory, "aoai-east")
        assert payloads["--foundry"]["endpoint"] == "https://aif.cognitiveservices.azure.com/"
        shown = "\n".join(summary.render_command(argv, payloads))
        assert "--foundry @<tempfile> is:" in shown
        assert '"endpoint": "https://aif.cognitiveservices.azure.com/"' in shown

    def test_a_command_with_no_file_argument_prints_one_line(self, settled, inventory):
        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        step = next(s for s in executor.run_phase("gateway") if s.capability_id == "gateway.create")
        [(argv, payloads)] = step.rehearsal()
        assert payloads == {}
        assert len(summary.render_command(argv, payloads)) == 1

    def test_a_step_read_back_without_payloads_still_prints(self):
        # `commands` outlives a run in the journal and `payloads` does not, so
        # the pairing has to tolerate a command that arrives without one.
        from migrate_apim.apply import Step

        step = Step("item:x", "provider.create", "providers",
                    commands=[["az", "aigateway", "create"]])
        assert step.rehearsal() == [(["az", "aigateway", "create"], {})]

    def test_a_credential_is_named_and_not_shown(self, settled, inventory):
        _, payloads = self._provider(settled, inventory, "meta-ai")
        shown = payloads["--custom"]["authentication"]["apiKey"]
        # Which credential is wired in is the reviewable half; the value is not.
        assert shown["value"] == (
            "<secret:namedValue/meta-ai-Authorization-LLM, resolved at apply time>"
        )
        # And the field beside it still reads, or the block answers nothing.
        assert shown["headerName"] == "Authorization"

    def test_the_resolved_credential_goes_to_the_file_and_nowhere_else(self, settled, inventory):
        # The one case that matters: an `--execute` run really does resolve the
        # secret. What is printed is taken upstream of that, from the builder's
        # own payload, so the value has no path to the display at all.
        from pathlib import Path

        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner(),
                            execute=True, skip_rehearsal=True,
                            arm_client=_Vault("sk-ant-liveCredentialNobodyShouldPrint"))
        path = executor._json_file({"authentication": {"kind": "ApiKey", "apiKey": {
            "headerName": "api-key",
            "value": {"$secretRef": "secret:namedValue/finance/claude-key"}}}})
        try:
            assert "sk-ant-liveCredentialNobodyShouldPrint" in Path(path).read_text()
            shown = json.dumps(executor._payloads[path])
            assert "sk-ant-liveCredentialNobodyShouldPrint" not in shown
            assert "secret:namedValue/finance/claude-key" in shown
        finally:
            Path(path).unlink()

    def test_a_credential_written_straight_into_a_decision_is_redacted(self, inventory, settled):
        # The telemetry item asks the operator for a `connectionString`, so a
        # payload can carry a credential that is no `$secretRef` and matches no
        # key pattern -- `InstrumentationKey=<guid>` looks like configuration.
        from migrate_apim.apply import _shown_payload

        shown = _shown_payload({"connectionString":
                                "InstrumentationKey=00000000-0000-0000-0000-000000000000;"
                                "IngestionEndpoint=https://x.in.applicationinsights.azure.com/"})
        assert "InstrumentationKey" not in shown["connectionString"]
        assert shown["connectionString"].startswith("<redacted:")

    def test_the_payload_stays_out_of_the_journal(self, settled, inventory):
        # Printing a payload is bounded by the run that prints it; writing one
        # to disk is one more place a credential could end up.
        journal = new_journal(settled)
        executor = Executor(settled, inventory, journal, runner=_Runner(), execute=True,
                            skip_rehearsal=True)
        executor.run_phase("providers")
        assert journal["steps"]
        for entry in journal["steps"]:
            assert "payloads" not in entry


class TestAFailedCheckIsNotACleanCheck:
    """A check that could not run must not read as one that found nothing."""

    def _collision_runner(self, returncode, stderr):
        class _R:
            calls = []

            def __call__(self, argv, _payload=None):
                if "resource" in argv[:2]:
                    return CommandResult(returncode, "", stderr)
                return CommandResult(1, "")
        return _R()

    def test_a_missing_resource_is_a_clean_check(self, settled, inventory):
        runner = self._collision_runner(1, "ResourceNotFound: ...was not found")
        codes = {f["code"] for f in preflight(settled, inventory, runner=runner)}
        assert "nameCollision" not in codes
        assert "nameCollisionUnknown" not in codes

    def test_a_denied_read_is_reported_as_unestablished(self, settled, inventory):
        runner = self._collision_runner(1, "AuthorizationFailed: does not have permission")
        finding = next(f for f in preflight(settled, inventory, runner=runner)
                       if f["code"] == "nameCollisionUnknown")
        assert "AuthorizationFailed" in finding["message"]

    def test_an_untried_secret_recipe_is_declared(self, settled, inventory):
        codes = {f["code"] for f in preflight(settled, inventory, runner=_Runner())}
        # The fixture's providers authenticate with a key, so something is needed.
        if codes & {"secretNotRetrievable", "secretMissing"}:
            pytest.skip("fixture has no retrievable secrets to report")
        assert "secretRetrievalUntried" in codes

    def test_acknowledgement_does_not_claim_to_gate_writing(self, settled, inventory):
        finding = next(f for f in preflight(settled, inventory, runner=_Runner())
                       if f["code"] == "prerequisites")
        assert "does not gate writing" in finding["remedy"]


class TestVerificationThatChecksNothing:
    def test_an_empty_desired_shape_is_not_comparable(self):
        from migrate_apim.apply import _comparable

        assert _comparable({"a": 1}) is True
        assert _comparable({}) is False
        assert _comparable({"a": {}, "b": []}) is False
        assert _comparable([None, None]) is False
        assert _comparable({"a": {"b": "x"}}) is True

    def test_a_write_with_nothing_checkable_is_unverified_not_verified(self, settled, inventory):
        # _subset is satisfied by anything here, so "verified" would be a claim
        # about configuration that no read established.
        from migrate_apim.apply import _DESIRED

        obj = next(
            o
            for item in settled["items"] if item.get("capabilityId") == "model.create"
            for o in (item.get("target") or {}).get("objects") or []
        )
        reads = {obj["name"]: {"name": obj["name"], "properties": {"anything": "at all"}}}
        _DESIRED["model.create"] = lambda _e, o: {}
        try:
            executor = Executor(settled, inventory, new_journal(settled), runner=_Runner(reads=reads),
                                execute=True, skip_rehearsal=True)
            steps = [s for s in executor.run_phase("models") if s.capability_id == "model.create"]
            # The one with a stubbed read-back: present, but nothing comparable.
            assert steps[0].status == "unverified", steps[0].detail
            assert "nothing in it could be compared" in steps[0].detail
            assert not any(s.status == "verified" for s in steps)
        finally:
            from migrate_apim.apply import _model_desired
            _DESIRED["model.create"] = _model_desired


class TestAPhaseDeclaresWhatItLeavesBehind:
    def test_work_with_no_builder_is_named_by_its_phase(self, settled, inventory, no_builder_for):
        # Read through the module: the fixture rebinds the attribute, so a name
        # imported before it ran still points at the unpatched set.
        from migrate_apim import apply as apply_mod

        no_builder_for("model.policy", "policy.update")
        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        named = {e["capabilityId"] for phase in PHASES for e in executor.unperformable(phase)}
        planned = {
            i["capabilityId"] for i in settled["items"]
            if i.get("status") in {"ready", "adapted"} and i.get("capabilityId")
            and (i.get("target") or {}).get("objects")
        }
        assert named == {c for c in planned if c not in apply_mod.AUTHORED_HERE}
        assert named, "the patched gap should leave something unperformable"

    def test_a_model_lookup_failure_is_not_reported_as_an_absent_model(self, settled, inventory):
        class _Denied:
            def __call__(self, argv, _payload=None):
                if "model" in argv and "show" in argv:
                    return CommandResult(1, "", "AuthorizationFailed: no access")
                return CommandResult(1, "")

        executor = Executor(settled, inventory, new_journal(settled), runner=_Denied(),
                            execute=True, skip_rehearsal=True)
        steps = [s for s in executor.run_phase("aliases") if s.capability_id == "alias.create"]
        detail = " ".join(s.detail for s in steps)
        assert "AuthorizationFailed" in detail
        assert "run the models phase first" not in detail


class TestCliArgumentContracts:
    """Shapes the az CLI requires, each verified against a live gateway once.

    These are the failures a unit test catches and a reading does not: the
    command exits zero and the object is created wrong.
    """

    def _argv_for(self, settled, inventory, capability):
        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        steps = [s for s in executor.run_phase(PHASE_FOR_CAPABILITY[capability])
                 if s.capability_id == capability]
        assert steps
        return [cmd for s in steps for cmd in s.commands]

    def test_supported_endpoints_is_one_flag_with_many_values(self, settled, inventory):
        # Repeating the flag keeps only the last value, so a model the plan
        # gave two routes was registered on one.
        multi = self._argv_for(settled, inventory, "model.create")
        for argv in multi:
            assert argv.count("--supported-endpoints") <= 1, " ".join(argv)
        two_route = [argv for argv in multi
                     if "--supported-endpoints" in argv
                     and len([a for a in argv[argv.index("--supported-endpoints") + 1:]
                              if a.startswith("/")]) > 1]
        assert two_route, "the fixture should plan a model with more than one route"

    def test_backend_model_uses_shorthand_brace_form(self, settled, inventory):
        for argv in self._argv_for(settled, inventory, "alias.create"):
            if "--backend-model" not in argv:
                continue
            value = argv[argv.index("--backend-model") + 1]
            # `resource-id=<id> priority=0` parses as one bare id with the rest
            # glued on, and the service rejects it.
            assert value.startswith("{") and value.endswith("}"), value
            assert "resource-id:" in value and "priority:" in value and "weight:" in value
            # A space ends the token, so the whole object must be space-free --
            # including the rehearsal placeholder an operator might paste.
            assert " " not in value, value


class TestMcpEndpointContracts:
    def test_an_mcp_source_carries_the_absolute_endpoint_url(self, settled):
        for item in settled["items"]:
            if item.get("capabilityId") != "mcp.create":
                continue
            for obj in (item.get("target") or {}).get("objects") or []:
                for endpoint in obj.get("endpoints") or []:
                    if endpoint.get("kind") == "mcp":
                        url = endpoint["mcp"]["url"]
                        # A bare backend host points the gateway at the site root.
                        assert url.rstrip("/") != url[:8] + url[8:].split("/")[0]
                        assert url.count("/") >= 3, url

    def test_every_source_has_the_namespace_the_cli_requires(self, settled):
        seen = []
        for item in settled["items"]:
            if item.get("capabilityId") != "mcp.create":
                continue
            for obj in (item.get("target") or {}).get("objects") or []:
                namespaces = [e.get("namespace") for e in obj.get("endpoints") or []]
                assert all(namespaces), f"{item['id']} has a source with no namespace"
                assert len(set(namespaces)) == len(namespaces), "namespaces must be unique"
                seen += namespaces
        assert seen, "the fixture should plan at least one tool server"


class TestThePhaseChecklist:
    """The run says where it is, every time, without being asked.

    One phase per turn only reads as progress against the other seven, and the
    list has to come from the journal: a list kept by hand -- or by whatever is
    driving the tool -- drifts from the run exactly when it matters.
    """

    def _journal(self, plan, statuses):
        journal = new_journal(plan)
        for step in steps_for(plan):
            status = statuses.get(step.phase)
            if status:
                journal["steps"].append({"itemId": step.item_id, "status": status, "detail": ""})
        return journal

    def test_a_phase_of_nothing_but_manual_work_still_appears(self, settled, no_builder_for):
        # It has no steps, so --next-phase passes over it and nothing ever
        # reports it. Left off the list too, the work simply disappears.
        no_builder_for("model.policy", "policy.update")
        manual = {e["phase"] for e in unperformable_for(settled)}
        assert manual, "the fixture should plan work this tool cannot perform"
        listed = summary.render_phases(self._journal(settled, {}), steps_for(settled),
                                       plan=settled)
        for phase in manual:
            line = next((l for l in listed if l.split()[0] == phase), None)
            assert line, f"{phase} is missing from the checklist"
            assert "by hand" in line, line

    def test_written_but_unconfirmed_counts_as_done_and_says_so(self, settled, inventory):
        journal = self._journal(settled, {"gateway": "unverified"})
        line = next(l for l in summary.render_phases(journal, steps_for(settled), plan=settled)
                    if l.split()[0] == "gateway")
        assert "complete" in line and "unconfirmed" in line, line
        # The checklist and the executor have to agree: calling it pending here
        # would point at a phase --next-phase will never hand back.
        executor = Executor(settled, inventory, journal, execute=False)
        assert executor.next_phase() != "gateway"

    def test_a_stuck_phase_reads_stopped(self, settled):
        journal = self._journal(settled, {"gateway": "failed"})
        line = next(l for l in summary.render_phases(journal, steps_for(settled), plan=settled)
                    if l.split()[0] == "gateway")
        assert "stopped" in line, line

    def test_the_phase_being_run_is_marked(self, settled):
        lines = summary.render_phases(self._journal(settled, {}), steps_for(settled),
                                      plan=settled, current="models")
        marked = [l for l in lines if l.startswith(">")]
        assert len(marked) == 1 and marked[0].split()[1] == "models", lines

    def test_running_a_phase_prints_the_checklist_without_being_asked(
        self, settled, inventory, tmp_path, monkeypatch, capsys
    ):
        from migrate_apim import apply as apply_mod, cli

        monkeypatch.setattr(apply_mod, "_run", lambda argv, payload=None: CommandResult(1, ""))
        plan_path = tmp_path / "plan.json"
        inventory_path = tmp_path / "inventory.json"
        plan_path.write_text(json.dumps(settled))
        inventory_path.write_text(json.dumps(inventory))

        cli.main(["apply", "--plan", str(plan_path), "--inventory", str(inventory_path),
                  "--journal", str(tmp_path / "journal.json"), "--next-phase"])

        err = capsys.readouterr().err
        assert "> gateway" in err, err
        # Not just the phase it is in: the ones after it are the rest of the run.
        for phase in ("identity", "providers", "models", "aliases", "toolServers"):
            assert phase in err, err


class TestAStoppedPhaseSaysWhatIsStillReachable:
    """A stop comes back for as long as it stands, and names what else there is.

    `--next-phase` returns the first phase that is not complete, and a phase
    stopped on a stuck step never is, so it is handed back on every run. That
    is the answer the tool should give -- re-running the phase is how a fix is
    confirmed -- but nothing said so, and the repeat read as the tool being out
    of moves. The lab that found it worked the rest of its migration out by
    naming every later phase to `--phase` by hand.
    """

    def _journal(self, plan, statuses):
        journal = new_journal(plan)
        for step in steps_for(plan):
            if status := statuses.get(step.phase):
                journal["steps"].append({"itemId": step.item_id, "status": status, "detail": ""})
        return journal

    def test_the_stopped_phase_is_still_what_next_phase_returns(self, settled, inventory):
        journal = self._journal(settled, {"gateway": "failed"})
        executor = Executor(settled, inventory, journal, execute=False)
        # Passing over it would turn a stop into a shrug, which is the failure
        # mode this tool exists to avoid. What was missing is a sentence, not a
        # different answer.
        assert executor.next_phase() == "gateway"

    def test_it_names_the_later_phases_that_still_have_steps(self, settled):
        journal = self._journal(settled, {"gateway": "failed"})
        steps = steps_for(settled)
        later = [p for p in summary.phases_remaining(journal, steps) if p != "gateway"]
        assert later, "the fixture should plan work after the gateway phase"

        text = " ".join(summary.render_stopped(journal, steps, "gateway"))
        assert "--next-phase returns gateway until it completes" in text, text
        assert "--phase" in text, text
        for phase in later:
            assert phase in text, text

    @pytest.mark.parametrize("earlier_status", [None, "failed"])
    def test_an_explicit_later_stop_names_the_actual_next_phase(
        self, settled, inventory, earlier_status
    ):
        statuses = {"providers": "failed"}
        if earlier_status:
            statuses["gateway"] = earlier_status
        journal = self._journal(settled, statuses)
        executor = Executor(settled, inventory, journal, execute=False)
        assert executor.next_phase() == "gateway"
        text = " ".join(summary.render_stopped(journal, steps_for(settled), "providers"))
        assert "--next-phase returns gateway until it completes" in text, text
        assert "--next-phase returns providers" not in text, text
        assert "models" in text, text

    def test_a_phase_already_done_is_not_offered_again(self, settled):
        # `identity` is verified, so naming it to `--phase` would send somebody
        # at work the tool will not re-run. The list is the remaining ones.
        journal = self._journal(settled, {"gateway": "failed", "identity": "verified"})
        text = " ".join(summary.render_stopped(journal, steps_for(settled), "gateway"))
        assert "identity" not in text, text
        assert "providers" in text, text

    def test_it_does_not_vouch_for_the_later_phases(self, settled):
        # `models` names the provider this phase was to create. That `--phase`
        # can reach it is a fact about this tool; that it would succeed would be
        # a claim about the gateway, which nothing here read.
        journal = self._journal(settled, {"providers": "failed"})
        text = " ".join(summary.render_stopped(journal, steps_for(settled), "providers"))
        assert "models" in text, text
        assert "may name an object providers was to create" in text, text
        assert "depends on whether that object is already there" in text, text

    def test_a_stop_in_the_last_phase_with_steps_says_nothing(self, settled):
        plan = copy.deepcopy(settled)
        plan["items"] = [i for i in plan["items"] if i.get("capabilityId") == "gateway.create"]
        journal = self._journal(plan, {"gateway": "failed"})
        # There is nowhere else to go, so the repeat is the whole truth. A
        # pointer at phases this plan does not hold is noise on the lines
        # somebody reads when a run has just stopped.
        assert summary.render_stopped(journal, steps_for(plan), "gateway") == []

    def test_a_real_run_says_it_under_the_stop_and_again_on_the_repeat(
        self, settled, inventory, tmp_path, monkeypatch, capsys
    ):
        from migrate_apim import apply as apply_mod, cli

        # Every read finds nothing and every write is refused: the gateway step
        # fails, its phase stops, and identity through keys still hold steps.
        monkeypatch.setattr(apply_mod, "_run",
                            lambda argv, payload=None: CommandResult(1, "", "boom"))
        plan_path, inventory_path = tmp_path / "plan.json", tmp_path / "inventory.json"
        plan_path.write_text(json.dumps(settled))
        inventory_path.write_text(json.dumps(inventory))
        argv = ["apply", "--plan", str(plan_path), "--inventory", str(inventory_path),
                "--journal", str(tmp_path / "journal.json")]

        cli.main(argv + ["--next-phase"])
        capsys.readouterr()
        assert cli.main(argv + ["--next-phase", "--execute"]) == 1
        stopped = capsys.readouterr().err
        assert "Stopped in gateway." in stopped, stopped
        under = stopped.split("Stopped in gateway.")[1]
        assert "--next-phase returns gateway until it completes" in under, stopped
        assert "models" in under, stopped

        # And again on the next run. The phase is handed back, so the sentence
        # that explains why has to be handed back with it -- told once, it is
        # the turn before the one where somebody concludes the run is over.
        assert cli.main(argv + ["--next-phase", "--execute"]) == 1
        again = capsys.readouterr().err
        assert "Phase gateway" in again, again
        assert "--next-phase returns gateway until it completes" in again, again


class TestTheClosingPortalCheck:
    """A finished run ends by sending someone to look at the gateway.

    Every check this tool makes is a management read-back, so the moment the
    phases run out is the moment "it was provisioned" stops being evidence.
    The link is printed built, because nobody assembles a URL out of a resource
    id by hand.
    """

    def _cli(self, plan, inventory, tmp_path, monkeypatch, extra):
        from migrate_apim import apply as apply_mod, cli

        created: dict = {}

        def fake_az(argv, payload=None):
            if "resource" in argv[:2]:
                return CommandResult(1, "")  # no name collision
            if "show" in argv:
                return CommandResult(0, json.dumps(created)) if created else CommandResult(1, "")
            created.update({"name": "gw", "location": "West US 2"})
            return CommandResult(0, json.dumps(created))

        monkeypatch.setattr(apply_mod, "_run", fake_az)
        plan_path, inventory_path = tmp_path / "plan.json", tmp_path / "inventory.json"
        plan_path.write_text(json.dumps(plan))
        inventory_path.write_text(json.dumps(inventory))
        return cli.main(["apply", "--plan", str(plan_path), "--inventory", str(inventory_path),
                         "--journal", str(tmp_path / "journal.json")] + extra)

    def test_the_url_is_the_host_and_the_resource_id(self):
        from migrate_apim.ids import portal_url

        url = portal_url(TARGET)
        # An ARM id already starts with a slash; joining with another gives
        # `//subscriptions/...`, which is a different path.
        assert url == f"https://ai.gateway.azure.com{TARGET}/overview"
        assert "//subscriptions" not in url

    def test_a_management_url_target_still_produces_one_link(self):
        from migrate_apim.ids import portal_url

        assert portal_url(f"https://management.azure.com{TARGET}") == \
            f"https://ai.gateway.azure.com{TARGET}/overview"

    def test_anything_that_is_not_a_resource_id_produces_no_link(self):
        from migrate_apim.ids import portal_url

        # Better to print the portal root than a link built from a bare name.
        assert portal_url(None) is None
        assert portal_url("") is None
        assert portal_url("gw") is None

    def test_the_last_phase_prints_where_to_verify(
        self, settled, inventory, tmp_path, monkeypatch, capsys
    ):
        import copy

        plan = copy.deepcopy(settled)
        plan["items"] = [i for i in plan["items"] if i.get("capabilityId") == "gateway.create"]
        self._cli(plan, inventory, tmp_path, monkeypatch, ["--next-phase"])
        self._cli(plan, inventory, tmp_path, monkeypatch, ["--next-phase", "--execute"])

        err = capsys.readouterr().err
        assert "No phases remain." in err, err
        assert f"https://ai.gateway.azure.com{TARGET}/overview" in err, err
        # Directly under "Phase ... complete", a line of the form "X is not
        # working" reads as a failed migration. The distinction being drawn is
        # between provisioned and serving, so it is drawn in those words.
        assert "These objects exist" in err, err
        assert "not working" not in err, err

    def test_a_phase_with_work_left_does_not_send_anyone_to_verify(
        self, settled, inventory, tmp_path, monkeypatch, capsys
    ):
        self._cli(settled, inventory, tmp_path, monkeypatch, ["--next-phase"])
        self._cli(settled, inventory, tmp_path, monkeypatch, ["--next-phase", "--execute"])

        err = capsys.readouterr().err
        # Mid-run, "go and check the gateway" reads as a finished migration.
        assert "Next: identity." in err, err
        assert "ai.gateway.azure.com" not in err, err

    def test_status_on_a_finished_run_says_it_too(self, settled):
        journal = new_journal(settled)
        for step in steps_for(settled):
            journal["steps"].append({"itemId": step.item_id, "status": "verified", "detail": ""})
        rendered = summary.render_journal(journal, steps_for(settled), settled)
        assert f"https://ai.gateway.azure.com{TARGET}/overview" in rendered, rendered

    def test_an_untouched_run_does_not(self, settled):
        rendered = summary.render_journal(new_journal(settled), steps_for(settled), settled)
        assert "ai.gateway.azure.com" not in rendered, rendered

    def test_the_closing_lines_name_work_nobody_applied(self, settled, no_builder_for):
        # `--next-phase` passes over a phase with no steps, so a plan whose
        # policies and keys phases hold only manual items ends with "No phases
        # remain" while none of it has happened. Said plainly, above the link.
        no_builder_for("model.policy", "policy.update")
        journal = new_journal(settled)
        for step in steps_for(settled):
            journal["steps"].append({"itemId": step.item_id, "status": "verified", "detail": ""})
        assert not summary.phases_remaining(journal, steps_for(settled))
        outstanding = unperformable_for(settled)
        assert outstanding, "the fixture should leave work this tool cannot apply"

        closing = "\n".join(summary.render_verify(journal, settled))
        assert f"{len(outstanding)} item(s)" in closing, closing
        assert "were not applied" in closing, closing
        for phase in {e["phase"] for e in outstanding}:
            assert phase in closing, closing

    def test_a_plan_this_tool_can_fully_apply_says_nothing_about_manual_work(self, settled):
        import copy

        plan = copy.deepcopy(settled)
        manual = {e["itemId"] for e in unperformable_for(plan)}
        plan["items"] = [i for i in plan["items"] if i["id"] not in manual]
        closing = "\n".join(summary.render_verify(new_journal(plan), plan))
        assert "not applied" not in closing, closing

    def test_a_real_run_ending_with_manual_work_prints_the_whole_block(
        self, settled, inventory, tmp_path, monkeypatch, capsys, no_builder_for
    ):
        import copy

        no_builder_for("model.policy", "policy.update")

        # The gateway step plus every by-hand item: the run finishes in the
        # gateway phase while policies and keys hold work with no builder, which
        # is the shape that made "No phases remain" misleading.
        plan = copy.deepcopy(settled)
        manual = {e["itemId"] for e in unperformable_for(plan)}
        assert manual, "the fixture should leave work this tool cannot apply"
        plan["items"] = [i for i in plan["items"]
                         if i.get("capabilityId") == "gateway.create" or i["id"] in manual]

        self._cli(plan, inventory, tmp_path, monkeypatch, ["--next-phase"])
        self._cli(plan, inventory, tmp_path, monkeypatch, ["--next-phase", "--execute"])

        err = capsys.readouterr().err
        assert "No phases remain." in err, err
        assert f"{len(manual)} item(s) in this plan have no builder here" in err, err
        assert f"https://ai.gateway.azure.com{TARGET}/overview" in err, err
        # The order matters: the link last is what the reader leaves with.
        assert err.index("were not applied") < err.index("ai.gateway.azure.com"), err


class TestPreflightAsksForTheList:
    """The checklist is only useful if somebody keeps one.

    A migration runs one phase per invocation across many turns, so the run is
    held together by a list outside the tool. An agent driving this read the
    instruction in the skill and still did not make one, so the tool says it at
    the moment it applies -- preflight, before any phase has run.
    """

    def _preflight(self, plan, inventory, tmp_path, monkeypatch):
        from migrate_apim import apply as apply_mod, cli

        monkeypatch.setattr(apply_mod, "_run", lambda argv, payload=None: CommandResult(1, ""))
        plan_path, inventory_path = tmp_path / "plan.json", tmp_path / "inventory.json"
        plan_path.write_text(json.dumps(plan))
        inventory_path.write_text(json.dumps(inventory))
        return cli.main(["apply", "--plan", str(plan_path), "--inventory", str(inventory_path),
                         "--journal", str(tmp_path / "journal.json"), "--preflight"])

    def test_preflight_asks_for_one_task_per_phase(
        self, settled, inventory, tmp_path, monkeypatch, capsys
    ):
        self._preflight(settled, inventory, tmp_path, monkeypatch)
        err = capsys.readouterr().err
        assert "task list" in err, err
        assert "one entry per phase" in err, err
        # Right under the list it is asking to be copied, not adrift in the
        # preflight findings above it.
        assert err.index("Phases to run:") < err.index("task list"), err

    def test_a_phase_run_does_not_repeat_the_ask(
        self, settled, inventory, tmp_path, monkeypatch, capsys
    ):
        """Said once. Repeated every phase it becomes noise to scroll past."""
        from migrate_apim import apply as apply_mod, cli

        monkeypatch.setattr(apply_mod, "_run", lambda argv, payload=None: CommandResult(1, ""))
        plan_path, inventory_path = tmp_path / "plan.json", tmp_path / "inventory.json"
        plan_path.write_text(json.dumps(settled))
        inventory_path.write_text(json.dumps(inventory))
        cli.main(["apply", "--plan", str(plan_path), "--inventory", str(inventory_path),
                  "--journal", str(tmp_path / "journal.json"), "--next-phase"])
        assert "task list" not in capsys.readouterr().err


class TestPolicyAndKeyBuilders:
    """The phases that used to run no steps at all.

    A migration reported "No phases remain" with the token limits never set,
    because `policies` and `keys` held items nothing could build. These are the
    argv shapes those builders produce.
    """

    def _build(self, settled, inventory, capability, obj, decision=None):
        from migrate_apim.apply import Step

        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        step = Step(item_id="item:test", capability_id=capability,
                    phase=PHASE_FOR_CAPABILITY[capability], objects=[obj])
        argv, files = executor._build(step, {**obj, **({"decision": decision} if decision else {})})
        for path in files:
            import os
            os.unlink(path)
        return argv

    # -- model policy ---------------------------------------------------

    def _token_limit(self, **overrides):
        return {"type": "tokenLimit", "modelName": "gpt-4o", "providerName": "aoai-east",
                "settings": {"count": "10000"}, **overrides}

    def test_a_token_limit_is_set_on_one_model_of_one_provider(self, settled, inventory):
        argv = self._build(settled, inventory, "model.policy", self._token_limit(),
                           decision="identity")
        assert argv[:5] == ["az", "aigateway", "model", "policy", "set"]
        assert argv[argv.index("-n") + 1] == "gpt-4o"
        assert argv[argv.index("--provider-name") + 1] == "aoai-east"
        assert argv[argv.index("--token-limit") + 1] == "10000"
        # APIM's attribute is tokens-per-minute, so the period is not a guess.
        assert argv[argv.index("--token-period") + 1] == "minute"

    def test_the_counter_comes_from_the_settled_decision(self, settled, inventory):
        argv = self._build(settled, inventory, "model.policy", self._token_limit(),
                           decision="identity+ipAddress")
        dimensions = argv[argv.index("--token-counter-key") + 1:]
        assert dimensions[:2] == ["identity", "ipAddress"], argv
        # One flag, many values: repeating it keeps only the last.
        assert argv.count("--token-counter-key") == 1, argv

    def test_pooled_sends_no_counter_at_all(self, settled, inventory):
        """One counter for everyone is the absence of a dimension, not a value."""
        argv = self._build(settled, inventory, "model.policy", self._token_limit(),
                           decision="pooled")
        assert "--token-counter-key" not in argv, argv

    def test_a_counter_the_target_cannot_partition_by_is_refused(self, settled, inventory):
        with pytest.raises(ApplyError, match="not a counter"):
            self._build(settled, inventory, "model.policy", self._token_limit(),
                        decision="@(context.Subscription.Id)")

    def test_a_policy_with_no_model_is_refused_rather_than_guessed(self, settled, inventory):
        obj = self._token_limit()
        obj.pop("modelName")
        with pytest.raises(ApplyError, match="no model registration"):
            self._build(settled, inventory, "model.policy", obj, decision="identity")

    # -- gateway-wide baseline ------------------------------------------

    def test_a_rate_limit_becomes_the_gateway_baseline(self, settled, inventory):
        argv = self._build(settled, inventory, "policy.update",
                           {"type": "requestRateLimit",
                            "settings": {"callsPerPeriod": "60", "periodSeconds": "60"}},
                           decision="identity")
        assert argv[:4] == ["az", "aigateway", "policy", "set-rate-limit"]
        assert argv[argv.index("--calls-per-period") + 1] == "60"
        assert argv[argv.index("--period-seconds") + 1] == "60"

    def test_an_ip_filter_carries_its_ranges(self, settled, inventory):
        argv = self._build(settled, inventory, "policy.update",
                           {"type": "ipFilter",
                            "settings": {"action": "allow",
                                         "ranges": ["10.0.0.0-10.0.0.255", "192.168.1.1"]}})
        assert argv[:4] == ["az", "aigateway", "policy", "set-ip-filter"]
        assert argv[argv.index("--action") + 1] == "Allow"
        assert argv[argv.index("--allowed-ips") + 1:argv.index("-o")] == \
            ["10.0.0.0-10.0.0.255", "192.168.1.1"]

    def test_apims_forbid_becomes_the_targets_deny(self, settled, inventory):
        """The two vocabularies differ on the commoner of the two actions.

        APIM writes `forbid`; the CLI takes Allow or Deny. Capitalising the
        source word gave `Forbid`, which the CLI rejects -- and a block list is
        the likelier thing for an instance to be carrying.
        """
        argv = self._build(settled, inventory, "policy.update",
                           {"type": "ipFilter",
                            "settings": {"action": "forbid", "ranges": ["192.0.2.1-192.0.2.254"]}})
        assert argv[argv.index("--action") + 1] == "Deny"

    def test_an_action_from_neither_vocabulary_is_refused(self, settled, inventory):
        with pytest.raises(ApplyError, match="not an IP filter action"):
            self._build(settled, inventory, "policy.update",
                        {"type": "ipFilter", "settings": {"action": "block", "ranges": ["10.0.0.1"]}})

    def test_an_ip_filter_with_no_ranges_refuses_rather_than_allowing_nothing(
        self, settled, inventory
    ):
        """An empty allow-list is not a filter; it is an outage."""
        with pytest.raises(ApplyError, match="no addresses"):
            self._build(settled, inventory, "policy.update",
                        {"type": "ipFilter", "settings": {"action": "allow"}})

    # -- keys and telemetry ---------------------------------------------

    def test_a_key_is_created_by_name_and_never_carries_a_value(self, settled, inventory):
        argv = self._build(settled, inventory, "key.create",
                           {"name": "developers", "displayName": "All APIs subscription"})
        assert argv[:4] == ["az", "aigateway", "api-key", "create"]
        assert argv[argv.index("-n") + 1] == "developers"
        # APIM's key cannot move. Anything that looked like one being carried
        # across would be a value this tool invented.
        assert not any(flag in argv for flag in ("--value", "--primary-key", "--secondary-key"))

    @pytest.mark.parametrize("obj", [
        {"name": "master"},
        {"name": "MASTER"},
        {"name": "renamed", "replaces": {"subscriptionId": "subscription:master"}},
    ])
    def test_master_is_refused_even_without_preflight(self, settled, inventory, obj):
        with pytest.raises(ApplyError, match="prereq:caller-rbac"):
            self._build(settled, inventory, "key.create", obj)

    def test_a_telemetry_exporter_sends_its_destination_through_a_file(self, settled, inventory):
        argv = self._build(settled, inventory, "telemetry.create",
                           {"name": "appinsights", "kind": "ApplicationInsights",
                            "settings": {"connectionString": "InstrumentationKey=00000000"}})
        assert argv[:4] == ["az", "aigateway", "telemetry-exporter", "create"]
        value = argv[argv.index("--application-insights") + 1]
        # A connection string carries an instrumentation key, so it goes the way
        # every other credential does: a 0600 file, never a scalar flag.
        assert value.startswith("@"), argv
        assert "InstrumentationKey" not in " ".join(argv)

    def test_an_exporter_with_nowhere_to_send_is_refused(self, settled, inventory):
        with pytest.raises(ApplyError, match="no destination"):
            self._build(settled, inventory, "telemetry.create",
                        {"name": "appinsights", "kind": "ApplicationInsights", "settings": {}})

    def test_every_builder_has_a_reader(self):
        from migrate_apim.apply import _BUILDERS, _READERS

        assert sorted(set(_BUILDERS) - set(_READERS)) == []


class TestATokenLimitReadsBackDifferentlyFromHowItIsWritten:
    """The shape a live gateway returned, pinned.

    The first execution against a real gateway wrote the policy correctly and
    reported "the object exists but does not match the desired state", because
    the planned object and the read-back are three kinds of different: `count`
    comes back a number, `counterKey` always an array, and `scope` is added by
    the service. Verified against aigw-moved-apim on 2026-11-13.
    """

    LIVE_READ = {
        "name": "gpt-4o",
        "properties": {
            "deployment": {"modelName": "gpt-4o", "modelVersion": "2024-11-20"},
            "displayName": None,
            "policies": [{
                "count": 10000,
                "counterKey": ["identity"],
                "period": "minute",
                "scope": "resource",
                "type": "tokenLimit",
            }],
            "providerKind": "Foundry",
            "supportedEndpoints": ["/openai/v1/chat/completions", "/openai/v1/responses"],
        },
    }

    def _desired(self, settled, inventory, obj):
        from migrate_apim.apply import _DESIRED

        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        return _DESIRED["model.policy"](executor, obj)

    def test_the_planned_object_matches_what_the_gateway_returned(self, settled, inventory):
        from migrate_apim.apply import _subset

        planned = {"type": "tokenLimit", "modelName": "gpt-4o",
                   "providerName": "a2a-intent-fdry-9a73-ai-endpoint",
                   "settings": {"count": "10000", "counterKey": "@(context.Subscription.Id)"},
                   "decision": "identity"}
        assert _subset(self._desired(settled, inventory, planned), self.LIVE_READ)

    def test_the_raw_planned_object_does_not(self, settled, inventory):
        """What the failure was: the plan's own shape against the read."""
        from migrate_apim.apply import _subset

        planned = {"type": "tokenLimit", "modelName": "gpt-4o",
                   "settings": {"count": "10000"}, "decision": "identity"}
        assert not _subset(planned, self.LIVE_READ)

    def test_a_different_ceiling_is_not_accepted(self, settled, inventory):
        from migrate_apim.apply import _subset

        planned = {"type": "tokenLimit", "modelName": "gpt-4o",
                   "settings": {"count": "500"}, "decision": "identity"}
        assert not _subset(self._desired(settled, inventory, planned), self.LIVE_READ)

    def test_a_different_counter_is_not_accepted(self, settled, inventory):
        from migrate_apim.apply import _subset

        planned = {"type": "tokenLimit", "modelName": "gpt-4o",
                   "settings": {"count": "10000"}, "decision": "ipAddress"}
        assert not _subset(self._desired(settled, inventory, planned), self.LIVE_READ)

    def test_the_service_added_scope_is_not_compared(self, settled, inventory):
        """It says nothing about this write, so asserting on it only breaks."""
        planned = {"type": "tokenLimit", "modelName": "gpt-4o",
                   "settings": {"count": "10000"}, "decision": "identity"}
        assert "scope" not in self._desired(settled, inventory, planned)["policies"][0]

    def test_a_pooled_counter_asserts_nothing_about_the_dimensions(self, settled, inventory):
        planned = {"type": "tokenLimit", "modelName": "gpt-4o",
                   "settings": {"count": "10000"}, "decision": "pooled"}
        assert "counterKey" not in self._desired(settled, inventory, planned)["policies"][0]

    def test_a_token_ceiling_is_not_read_as_a_call_rate(self, settled, inventory):
        """`count` is a token ceiling here and a call rate on a gateway-wide
        rate limit, where the two releases spell it differently. Settling that
        spelling must leave this one alone, or a model's quota would be
        compared against a rate and the two called equal."""
        from migrate_apim.apply import _matches

        planned = {"type": "tokenLimit", "modelName": "gpt-4o",
                   "settings": {"count": "10000"}, "decision": "identity"}
        assert _matches(self._desired(settled, inventory, planned), self.LIVE_READ)
        planned["settings"]["count"] = "500"
        assert not _matches(self._desired(settled, inventory, planned), self.LIVE_READ)

    def test_a_gateway_wide_limit_nobody_has_written_claims_nothing(self, settled, inventory):
        """A tokenLimit baseline has never been written from here, so its
        read-back shape is a guess, and a guess fails correct writes."""
        from migrate_apim.apply import _DESIRED, _comparable

        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        desired = _DESIRED["policy.update"](executor, {"type": "tokenLimit",
                                                       "settings": {"count": "60"}})
        assert not _comparable(desired)


class TestTheGatewayWideBaselineReadsBackAsAnArray:
    """The shape `policy list` returned, pinned.

    Verified against aigw-moved-apim on 2026-11-13, after the first
    `set-rate-limit` write: the read is the whole baseline array, the numbers
    come back as numbers where the plan holds the source attribute's strings,
    and `scope` is the service's own.
    """

    LIVE_READ = [{
        "callsPerPeriod": 100000,
        "counterKey": ["identity"],
        "periodSeconds": 60,
        "scope": "workspace",
        "type": "requestRateLimit",
    }]

    def _desired(self, settled, inventory, obj):
        from migrate_apim.apply import _DESIRED

        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        return _DESIRED["policy.update"](executor, obj)

    def _planned(self, **settings):
        return {"type": "requestRateLimit", "decision": "identity",
                "settings": {"callsPerPeriod": "100000", "periodSeconds": "60", **settings}}

    def test_the_planned_object_matches_what_the_gateway_returned(self, settled, inventory):
        from migrate_apim.apply import _subset

        assert _subset(self._desired(settled, inventory, self._planned()), self.LIVE_READ)

    def test_a_different_ceiling_is_not_accepted(self, settled, inventory):
        from migrate_apim.apply import _subset

        assert not _subset(self._desired(settled, inventory, self._planned(callsPerPeriod="5")),
                           self.LIVE_READ)

    def test_a_different_period_is_not_accepted(self, settled, inventory):
        from migrate_apim.apply import _subset

        assert not _subset(self._desired(settled, inventory, self._planned(periodSeconds="1")),
                           self.LIVE_READ)

    def test_the_service_added_scope_is_not_compared(self, settled, inventory):
        assert "scope" not in self._desired(settled, inventory, self._planned())[0]

    NOVEMBER_READ = [{
        "count": 100000,
        "counterKey": ["identity"],
        "period": "minute",
        "scope": "workspace",
        "type": "requestRateLimit",
    }]

    def test_the_words_a_later_release_stores_it_in_also_match(self, settled, inventory):
        """1.0.0b34 sends the rate as `count` and a period word, and `policy
        list` hands back whatever was stored. One baseline, two spellings."""
        from migrate_apim.apply import _matches

        assert _matches(self._desired(settled, inventory, self._planned()), self.NOVEMBER_READ)

    def test_a_different_rate_in_those_words_is_still_not_accepted(self, settled, inventory):
        from migrate_apim.apply import _matches

        assert not _matches(self._desired(settled, inventory, self._planned(callsPerPeriod="5")),
                            self.NOVEMBER_READ)

    def test_a_different_period_in_those_words_is_still_not_accepted(self, settled, inventory):
        from migrate_apim.apply import _matches

        assert not _matches(self._desired(settled, inventory, self._planned(periodSeconds="3600")),
                            self.NOVEMBER_READ)

    IP_FILTER_READ = [{
        "action": "deny",
        "cidrRanges": ["192.0.2.1/32", "192.0.2.2/31", "192.0.2.254/32"],
        "scope": "resource",
        "type": "ipFilter",
    }]

    def _filter(self, **settings):
        return {"type": "ipFilter",
                "settings": {"action": "forbid",
                             "ranges": ["192.0.2.1/32", "192.0.2.2/31", "192.0.2.254/32"],
                             **settings}}

    def test_an_ip_filter_matches_the_addresses_it_wrote(self, settled, inventory):
        from migrate_apim.apply import _subset

        # The read lowercases the action and files the ranges under a name the
        # command never used: cidrRanges, not --allowed-ips.
        assert _subset(self._desired(settled, inventory, self._filter()), self.IP_FILTER_READ)

    def test_a_filter_with_different_addresses_is_not_accepted(self, settled, inventory):
        """Comparing the type alone passed any filter at all, however wrong."""
        from migrate_apim.apply import _subset

        assert not _subset(
            self._desired(settled, inventory, self._filter(ranges=["10.0.0.0/8"])),
            self.IP_FILTER_READ,
        )

    def test_a_filter_that_allows_where_the_source_denied_is_not_accepted(self, settled, inventory):
        from migrate_apim.apply import _subset

        assert not _subset(self._desired(settled, inventory, self._filter(action="allow")),
                           self.IP_FILTER_READ)


class TestAToolServerReadsBackInTheShapeTheServiceStores:
    """The shape a live gateway returned, pinned.

    `mcp create` succeeded, `mcp show` reported `provisioningState: Succeeded`
    with the planned namespace, transport and URL, and an MCP `initialize` and
    `tools/list` against the published endpoint came back with the server's
    tools. The step reported "the object exists but does not match the desired
    state" anyway, because the write is translated on its way to the control
    plane: `required: true` is stored as `mode: "failClosed"`, the address moves
    to `mcp.endpoint.url`, and the service adds an endpoint id the plan could
    not have sent. Read from a gateway on the 1.0.0b34 extension; the id is a
    generated one, a placeholder here because its value is the service's.
    """

    PLANNED = {
        "name": "learn-mcp",
        "endpoints": [{
            "kind": "mcp",
            "required": True,
            "namespace": "learn-mcp",
            "mcp": {"url": "https://learn.microsoft.com/api/mcp",
                    "transport": "streamableHttp"},
        }],
    }

    LIVE_READ = {
        "name": "learn-mcp",
        "properties": {
            "provisioningState": "Succeeded",
            "endpoints": [{
                "id": "<generated by the service>",
                "kind": "mcp",
                "mode": "failClosed",
                "namespace": "learn-mcp",
                "mcp": {"endpoint": {"url": "https://learn.microsoft.com/api/mcp"},
                        "transport": "streamableHttp"},
            }],
        },
    }

    def _read(self, **source):
        read = copy.deepcopy(self.LIVE_READ)
        read["properties"]["endpoints"][0].update(source)
        return read

    def _step(self, settled, inventory, read):
        from migrate_apim.apply import Step

        executor = Executor(settled, inventory, new_journal(settled),
                            runner=_Runner(reads={"learn-mcp": read}),
                            execute=True, skip_rehearsal=True)
        return executor.run_step(Step(item_id="item:mcp/learn-mcp/registration",
                                      capability_id="mcp.create", phase="toolServers",
                                      objects=[copy.deepcopy(self.PLANNED)]))

    def test_the_planned_object_matches_what_the_gateway_returned(self):
        from migrate_apim.apply import _matches

        assert _matches(self.PLANNED, self.LIVE_READ)

    def test_the_planned_object_compared_raw_does_not(self):
        """What the failure was: the plan's own spelling against the read."""
        from migrate_apim.apply import _subset

        assert not _subset(self.PLANNED, self.LIVE_READ)

    def test_an_optional_source_where_a_required_one_was_planned_is_not_accepted(self):
        """The field decides whether a backend that is down shortens the tool
        list or fails discovery, so the two modes are not interchangeable."""
        from migrate_apim.apply import _matches

        assert not _matches(self.PLANNED, self._read(mode="failOpen"))

    def test_a_different_upstream_is_not_accepted(self):
        from migrate_apim.apply import _matches

        assert not _matches(self.PLANNED, self._read(
            mcp={"endpoint": {"url": "https://elsewhere.example/mcp"},
                 "transport": "streamableHttp"}))

    def test_a_different_transport_is_not_accepted(self):
        from migrate_apim.apply import _matches

        assert not _matches(self.PLANNED, self._read(
            mcp={"endpoint": {"url": "https://learn.microsoft.com/api/mcp"},
                 "transport": "sse"}))

    def test_a_different_namespace_is_not_accepted(self):
        """Every tool this source publishes is prefixed with it."""
        from migrate_apim.apply import _matches

        assert not _matches(self.PLANNED, self._read(namespace="something-else"))

    def test_a_server_with_no_sources_at_all_is_not_accepted(self):
        from migrate_apim.apply import _matches

        empty = copy.deepcopy(self.LIVE_READ)
        empty["properties"]["endpoints"] = []
        assert not _matches(self.PLANNED, empty)

    def test_the_service_generated_id_is_not_asked_of_the_plan(self):
        """The plan never sent one and could not have, so a read is not held to
        it -- in either direction."""
        from migrate_apim.apply import _matches

        read = self._read()
        del read["properties"]["endpoints"][0]["id"]
        assert _matches(self.PLANNED, read)

    def test_the_shape_an_earlier_release_returns_still_matches(self):
        """The catalogue pins 1.0.0b31, whose read is the shape the plan sends.
        Translating the plan into b34's names alone would have broken it."""
        from migrate_apim.apply import _matches

        assert _matches(self.PLANNED, {"name": "learn-mcp", "properties": {
            "endpoints": [copy.deepcopy(self.PLANNED["endpoints"][0])]}})

    def test_the_planner_builds_the_shape_this_pins(self, settled):
        """So the fixture above is the planner's object and not a likeness of
        one that could drift from it."""
        source = next(
            endpoint
            for item in settled["items"] if item.get("capabilityId") == "mcp.create"
            for obj in (item.get("target") or {}).get("objects") or []
            for endpoint in obj["endpoints"] if endpoint["kind"] == "mcp"
        )
        assert set(source) == set(self.PLANNED["endpoints"][0])
        assert set(source["mcp"]) == set(self.PLANNED["endpoints"][0]["mcp"])

    def test_a_correct_server_is_verified_rather_than_failed(self, settled, inventory):
        assert self._step(settled, inventory, self.LIVE_READ).status == "verified"

    def test_a_divergent_server_is_not_accepted_and_names_the_field(self, settled, inventory):
        step = self._step(settled, inventory, self._read(mode="failOpen"))
        # Not written over: `mcp create` would either replace a source somebody
        # set to failOpen on purpose, or be rejected for the name.
        assert step.status == "conflict"
        # "does not match the desired state" on its own left the operator two
        # shapes to diff by hand.
        assert "endpoints[0].mode" in step.detail, step.detail
        assert "failClosed" in step.detail and "failOpen" in step.detail, step.detail


class TestAProviderReadsBackUnderTheNamesTheServiceStores:
    """The same translation, on the object the providers phase writes.

    `model-provider create` takes `--kind` and a section holding a flat
    `endpoint` beside the credential that reaches it. 1.0.0b34 stores the kind
    as `modelProviderType`, wraps the endpoint, and lifts the credential out to
    sit beside the section, an api key becoming the request header it is sent
    as. None of that is a different registration, and all of it failed a
    read-back compared under the plan's names.

    Taken from the serializer the extension applies to every provider write and
    from the ARM shape the hand-written migrated-gateway template declares, not
    from a live read: no provider has been read back off b34 from here.
    """

    def _planned(self, settled, name):
        return next(
            obj
            for item in settled["items"] if item.get("capabilityId") == "provider.create"
            for obj in (item.get("target") or {}).get("objects") or []
            if obj["name"] == name
        )

    def _foundry_read(self, planned, **foundry):
        return {
            "name": planned["name"],
            "properties": {
                "modelProviderType": "Foundry",
                "displayName": planned["displayName"],
                "foundry": {"endpoint": {"url": planned["foundry"]["endpoint"]},
                            "resourceIds": planned["foundry"]["resourceIds"], **foundry},
                "authentication": {
                    "managedIdentity": {"resource": "https://cognitiveservices.azure.com/"}},
            },
        }

    def test_a_foundry_provider_matches_what_the_service_stores(self, settled):
        from migrate_apim.apply import _matches

        planned = self._planned(settled, "aoai-east")
        assert _matches(planned, self._foundry_read(planned))

    def test_compared_under_the_plans_names_it_does_not(self, settled):
        from migrate_apim.apply import _subset

        planned = self._planned(settled, "aoai-east")
        assert not _subset(planned, self._foundry_read(planned))

    def test_a_provider_pointed_at_a_different_account_is_not_accepted(self, settled):
        """The one thing a provider is: where the models behind it are called."""
        from migrate_apim.apply import _matches, _mismatch

        planned = self._planned(settled, "aoai-east")
        read = self._foundry_read(planned)
        read["properties"]["foundry"]["endpoint"]["url"] = "https://elsewhere.openai.azure.com/"
        assert not _matches(planned, read)
        assert "elsewhere" in _mismatch(planned, read)

    def test_a_provider_registered_on_a_different_resource_is_not_accepted(self, settled):
        from migrate_apim.apply import _matches

        planned = self._planned(settled, "aoai-east")
        assert not _matches(planned, self._foundry_read(
            planned, resourceIds=["/subscriptions/s/providers/Microsoft.CognitiveServices/"
                                  "accounts/somebody-elses"]))

    def test_the_title_the_service_returns_is_still_compared(self, settled):
        """A live `model-provider show` does return displayName, so it is a
        field the read establishes rather than one to excuse."""
        from migrate_apim.apply import _matches

        planned = self._planned(settled, "aoai-east")
        read = self._foundry_read(planned)
        read["properties"]["displayName"] = "something nobody planned"
        assert not _matches(planned, read)

    def test_an_api_key_provider_matches_the_header_it_is_stored_as(self, settled):
        from migrate_apim.apply import _matches

        planned = self._planned(settled, "meta-ai-openai-endpoint")
        assert _matches(planned, {
            "name": planned["name"],
            "properties": {
                "modelProviderType": "Custom",
                "displayName": planned["displayName"],
                "custom": {"endpoint": {"url": planned["custom"]["endpoint"]}},
                # The key itself comes back redacted, which is why the plan's
                # reference is not compared against it.
                "authentication": {"headers": [{"name": "Authorization", "value": "***"}]},
            },
        })

    def test_a_key_sent_under_a_different_header_is_not_accepted(self, settled):
        """The header is what the upstream reads the key from: the wrong one is
        an unauthenticated call, and the value cannot be checked to catch it."""
        from migrate_apim.apply import _matches

        planned = self._planned(settled, "meta-ai-openai-endpoint")
        assert not _matches(planned, {
            "name": planned["name"],
            "properties": {
                "modelProviderType": "Custom",
                "displayName": planned["displayName"],
                "custom": {"endpoint": {"url": planned["custom"]["endpoint"]}},
                "authentication": {"headers": [{"name": "api-key", "value": "***"}]},
            },
        })


class TestAnObjectAlreadyThereIsReconciledNotCreatedAgain:
    """Re-running a phase has to converge, and once did the opposite.

    The `providers` phase stopped for an unrelated reason. The operator
    registered the provider by hand, correctly, and ran the phase again: it sent
    the identical create, the service refused it again, and the run ended
    "8 in the plan, 3 failed, 5 verified" with all eight objects in the gateway
    and serving traffic. A journal that under-reports is least trustworthy
    exactly where somebody is relying on it to know what is left to do.

    A create is the case that cannot simply be repeated. `model-provider create`
    is documented as "not guaranteed create-only", so sending it again either
    overwrites what the operator fixed or is rejected for the name -- and the
    rejection names the command rather than the object already there.
    """

    GATEWAY_READ = {"name": "gw", "location": "West US 2"}

    def _planned(self, settled, name):
        return next(
            obj
            for item in settled["items"] if item.get("capabilityId") == "provider.create"
            for obj in (item.get("target") or {}).get("objects") or []
            if obj["name"] == name
        )

    def _stored(self, planned, **properties):
        """One Foundry provider in the shape 1.0.0b34 stores it in.

        The same shape the read-back translation is pinned against above, so
        these tests turn on what the step decides rather than on a likeness of
        a read that could drift from it.
        """
        return {
            "name": planned["name"],
            "properties": {
                "modelProviderType": "Foundry",
                "displayName": planned["displayName"],
                "foundry": {"endpoint": {"url": planned["foundry"]["endpoint"]},
                            "resourceIds": planned["foundry"]["resourceIds"]},
                "authentication": {
                    "managedIdentity": {"resource": "https://cognitiveservices.azure.com/"}},
                **properties,
            },
        }

    def _provider_step(self, settled, name="aoai-east"):
        return next(s for s in steps_for(settled)
                    if s.capability_id == "provider.create" and s.objects[0]["name"] == name)

    def _run(self, settled, inventory, runner, step):
        Executor(settled, inventory, new_journal(settled), runner=runner, execute=True,
                 skip_rehearsal=True).run_step(step)
        return step

    def test_a_provider_that_is_already_right_is_verified_without_a_create(
        self, settled, inventory
    ):
        planned = self._planned(settled, "aoai-east")
        runner = _Runner(reads={"aoai-east": self._stored(planned)})
        step = self._run(settled, inventory, runner, self._provider_step(settled))
        assert step.status == "verified", step.detail
        assert "already present" in step.detail
        assert not any("create" in argv for argv in runner.calls)

    def test_a_provider_that_is_there_and_different_is_not_created_again(
        self, settled, inventory
    ):
        """The live case: an object somebody else configured. Overwriting it
        loses their work and passing claims a configuration nothing checked."""
        planned = self._planned(settled, "aoai-east")
        wrong = self._stored(planned)
        wrong["properties"]["foundry"]["endpoint"]["url"] = "https://elsewhere.openai.azure.com/"
        runner = _Runner(reads={"aoai-east": wrong})
        step = self._run(settled, inventory, runner, self._provider_step(settled))
        assert step.status == "conflict", step.detail
        assert not any("create" in argv for argv in runner.calls)

    def test_it_names_the_field_that_diverges(self, settled, inventory):
        planned = self._planned(settled, "aoai-east")
        wrong = self._stored(planned)
        wrong["properties"]["displayName"] = "something nobody planned"
        runner = _Runner(reads={"aoai-east": wrong})
        step = self._run(settled, inventory, runner, self._provider_step(settled))
        assert "displayName" in step.detail, step.detail
        assert "something nobody planned" in step.detail, step.detail
        assert "nothing was overwritten" in step.detail, step.detail

    def test_the_settled_decision_is_not_held_against_the_read(self, settled, inventory):
        """`steps_for` writes the decision onto every object of an item that
        carries one, so a builder can reach it. No read returns it, and holding
        an object to it would report a tool server that is exactly as planned as
        a conflict -- harmless while the answer was "write it again"."""
        step = next(s for s in steps_for(settled)
                    if s.capability_id == "mcp.create" and s.objects[0].get("decision"))
        obj = step.objects[0]
        assert obj["decision"], "the fixture should settle a decision on this item"
        runner = _Runner(reads={obj["name"]: {
            "name": obj["name"], "properties": {"endpoints": copy.deepcopy(obj["endpoints"])}}})
        assert self._run(settled, inventory, runner, step).status == "verified", step.detail

    def test_a_setter_still_reconciles_by_writing(self, settled, inventory):
        """`model policy set` states the whole policy, so a divergent one is the
        write this step exists to perform. Refusing it would leave a ceiling
        nobody could ever correct."""
        from migrate_apim.apply import Step

        runner = _Runner(reads={"gpt-4o": {"properties": {"policies": [
            {"count": 500, "counterKey": ["identity"], "period": "minute",
             "scope": "resource", "type": "tokenLimit"},
        ]}}})
        step = self._run(settled, inventory, runner, Step(
            item_id="item:test", capability_id="model.policy", phase="policies",
            objects=[{"type": "tokenLimit", "modelName": "gpt-4o", "providerName": "aoai-east",
                      "settings": {"count": "10000"}, "decision": "identity"}]))
        assert step.status != "conflict", step.detail
        assert any("policy" in argv and "set" in argv for argv in runner.calls)

    def test_a_create_refused_for_a_name_that_is_taken_reads_the_object_back(
        self, settled, inventory
    ):
        """What read-before-write cannot cover on its own: a control-plane read
        that could not be performed and one that found nothing both arrive as
        None, so the step writes, and the refusal it earns is about the command.
        """
        planned = self._planned(settled, "aoai-east")
        runner = _Collides(self._stored(planned))
        step = self._run(settled, inventory, runner, self._provider_step(settled))
        assert step.status == "verified", step.detail
        assert "already present with the desired state" in step.detail
        assert "the write was refused" in step.detail

    def test_and_says_so_when_what_is_there_is_not_what_was_planned(self, settled, inventory):
        planned = self._planned(settled, "aoai-east")
        wrong = self._stored(planned)
        wrong["properties"]["foundry"]["resourceIds"] = ["/subscriptions/s/somebody-elses"]
        step = self._run(settled, inventory, _Collides(wrong), self._provider_step(settled))
        assert step.status == "conflict", step.detail
        assert "the write was refused" in step.detail

    def test_a_refusal_with_nothing_there_is_still_a_failure(self, settled, inventory):
        """The second read is a question, not an excuse: it answers only when it
        finds the object."""
        runner = _Runner(writes_ok=False)
        step = self._run(settled, inventory, runner, self._provider_step(settled))
        assert step.status == "failed", step.detail
        assert "boom" in step.detail

    def test_a_phase_whose_objects_all_exist_does_not_stay_stopped(self, settled, inventory):
        """The journal has to be able to recover. A phase that failed, and whose
        objects a person then put right, reads as complete on the next run --
        from the read, never from the earlier record."""
        journal = new_journal(settled)
        journal["steps"].append({
            "itemId": self._provider_step(settled).item_id, "status": "failed",
            "detail": "The displayName property is required."})
        journal["phases"] = {"providers": {"status": "stopped", "steps": 1}}
        gateway = next(s for s in steps_for(settled) if s.capability_id == "gateway.create")
        executor = Executor(settled, inventory, journal, execute=True, skip_rehearsal=True,
                            runner=_Runner(reads={"gw": self.GATEWAY_READ}))
        executor.run_phase("gateway")
        assert journal["phases"]["gateway"]["status"] == "complete"
        assert gateway.item_id in executor.verified()

    def test_a_conflicted_phase_stops_and_the_checklist_says_so(self, settled, inventory):
        """Not optimistic either: nothing was written, so nothing is complete."""
        journal = new_journal(settled)
        elsewhere = {"name": "gw", "location": "North Europe"}
        executor = Executor(settled, inventory, journal, runner=_Runner(reads={"gw": elsewhere}),
                            execute=True, skip_rehearsal=True)
        [step] = executor.run_phase("gateway")
        assert step.status == "conflict", step.detail
        assert journal["phases"]["gateway"]["status"] == "stopped"
        assert not executor.phase_complete("gateway")
        line = next(ln for ln in summary.render_phases(journal, steps_for(settled))
                    if ln.strip().startswith("gateway"))
        assert "stopped" in line, line

    def test_every_builder_says_what_its_write_does_to_an_object_already_there(self):
        """Declared per builder rather than inferred, because a capability added
        without an answer would take the default that caused this: send the
        create again and let the service decide."""
        from migrate_apim.apply import _BUILDERS, _WRITE_KIND

        assert sorted(_WRITE_KIND) == sorted(_BUILDERS)
        assert set(_WRITE_KIND.values()) == {"create", "set"}

    def test_the_journal_schema_declares_the_status_it_now_records(self, settled, inventory):
        """A cross-module contract: a status the enum does not list makes every
        journal holding one invalid, and the journal is what a migration is
        resumed from."""
        from migrate_apim.cli import validate_document

        journal = new_journal(settled)
        Executor(settled, inventory, journal,
                 runner=_Runner(reads={"gw": {"name": "gw", "location": "North Europe"}}),
                 execute=True, skip_rehearsal=True).run_phase("gateway")
        assert any(entry["status"] == "conflict" for entry in journal["steps"])
        assert validate_document(journal) == []

    def test_running_a_phase_twice_leaves_the_same_state_and_the_same_report(
        self, settled, inventory
    ):
        """Idempotence is the property all of this is for. The second run reads
        the object the first one created and writes nothing."""
        az = _Gateway()
        first = new_journal(settled)
        Executor(settled, inventory, first, runner=az, execute=True,
                 skip_rehearsal=True).run_phase("gateway")
        creates = len([argv for argv in az.calls if "create" in argv])

        second = new_journal(settled)
        [step] = Executor(settled, inventory, second, runner=az, execute=True,
                          skip_rehearsal=True).run_phase("gateway")
        assert creates == 1, az.calls
        assert len([argv for argv in az.calls if "create" in argv]) == 1
        assert step.status == "verified", step.detail
        assert ([(e["itemId"], e["status"]) for e in first["steps"]]
                == [(e["itemId"], e["status"]) for e in second["steps"]])
        assert first["phases"]["gateway"]["status"] == second["phases"]["gateway"]["status"]


class TestWhatDidNotTravelWithThePolicy:
    """`verified` has to mean the policy, not the part of it that mapped.

    A real `llm-token-limit` carried a 5000/Hourly quota and
    `estimate-prompt-tokens` beside the per-minute rate. Only the rate has a
    target field. The step applied it, said `verified`, and the quota was gone
    with nothing anywhere saying so.
    """

    def _detail(self, settled, inventory, obj):
        from migrate_apim.apply import Step

        executor = Executor(settled, inventory, new_journal(settled),
                            runner=_Runner(reads={"gpt-4o": {"properties": {"policies": [
                                {"count": 10000, "counterKey": ["identity"],
                                 "period": "minute", "scope": "resource", "type": "tokenLimit"},
                            ]}}}),
                            execute=True, skip_rehearsal=True)
        step = Step(item_id="item:test", capability_id="model.policy", phase="policies",
                    objects=[obj])
        return executor.run_step(step).detail

    def test_an_attribute_with_no_target_field_is_named_on_the_step(self, settled, inventory):
        detail = self._detail(settled, inventory, {
            "type": "tokenLimit", "modelName": "gpt-4o", "providerName": "aoai-east",
            "settings": {"count": "10000"}, "decision": "identity",
            "unmappedAttributes": {"token-quota": "5000", "token-quota-period": "Hourly"},
        })
        assert "token-quota=5000" in detail, detail
        assert "token-quota-period=Hourly" in detail, detail
        assert "no equivalent" in detail, detail

    def test_a_policy_that_mapped_whole_says_nothing_extra(self, settled, inventory):
        detail = self._detail(settled, inventory, {
            "type": "tokenLimit", "modelName": "gpt-4o", "providerName": "aoai-east",
            "settings": {"count": "10000"}, "decision": "identity",
            "unmappedAttributes": {},
        })
        assert "no equivalent" not in detail, detail


class TestAnExporterNeedsWhatTheServiceRequires:
    """Field names the service answered a wrong write with.

    `telemetry-exporter create` validates server-side: an OpenTelemetry
    exporter needs at least one of metricsEndpoint, logsEndpoint or
    tracesEndpoint, and an Application Insights one needs a connectionString.
    Learned from aigw-moved-apim rejecting both, and checked here so the phase
    stops with the field names in the message instead of a ValidationError for
    a shape the operator never saw in the plan.
    """

    def _build(self, settled, inventory, obj):
        from migrate_apim.apply import Step

        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        argv, files = executor._build(
            Step(item_id="item:test", capability_id="telemetry.create", phase="keys",
                 objects=[obj]), obj)
        for path in files:
            import os
            os.unlink(path)
        return argv

    def test_an_otlp_exporter_with_no_signal_endpoint_is_refused(self, settled, inventory):
        with pytest.raises(ApplyError, match="metricsEndpoint, logsEndpoint, tracesEndpoint"):
            self._build(settled, inventory, {
                "name": "otlp", "kind": "OpenTelemetry",
                # The shape this tool first invented, which the service rejects.
                "settings": {"endpoint": "https://otlp.example:4317"},
            })

    def test_any_one_of_the_three_signals_is_enough(self, settled, inventory):
        for field in ("metricsEndpoint", "logsEndpoint", "tracesEndpoint"):
            argv = self._build(settled, inventory, {
                "name": "otlp", "kind": "OpenTelemetry",
                "settings": {field: "https://otlp.example:4317/v1"},
            })
            assert "--open-telemetry" in argv

    def test_app_insights_without_a_connection_string_is_refused(self, settled, inventory):
        with pytest.raises(ApplyError, match="connectionString"):
            self._build(settled, inventory, {
                "name": "appinsights", "kind": "ApplicationInsights",
                "settings": {"instrumentationKey": "00000000"},
            })


class TestAGrantIsCheckedNotTakenOnTrust:
    """A run finished with the identity holding no access to any account.

    Role assignments are outside this resource provider, so they were raised as
    a prerequisite and acknowledged by hand -- "recorded, not checked". Every
    management read passed, the gateway was configured, and nothing in the run
    distinguished that from one that could serve traffic. The grant is readable,
    so it is read.
    """

    ACCOUNT = ("/subscriptions/s/resourceGroups/rg/providers/Microsoft.CognitiveServices"
               "/accounts/aif")
    ROLE = "53ca6127-db72-4b80-b1b0-d745d6d5456d"

    def _plan(self, settled):
        import copy

        plan = copy.deepcopy(settled)
        plan["prerequisites"] = [{
            "id": "prereq:foundry-rbac", "owner": "azure-administrator",
            "summary": "Grant the gateway identity data-plane access",
            "commands": [{"command": "az role assignment create ...",
                          "roleDefinitionId": self.ROLE, "scope": self.ACCOUNT}],
        }]
        return plan

    class _Gateway:
        """An az that knows the gateway's principal and what it is granted."""

        def __init__(self, assigned):
            self.assigned = assigned
            self.calls = []

        def __call__(self, argv, _payload=None):
            self.calls.append(argv)
            if argv[:3] == ["az", "aigateway", "show"]:
                return CommandResult(0, "11111111-2222-3333-4444-555555555555\n")
            if argv[:4] == ["az", "role", "assignment", "list"]:
                return CommandResult(0, json.dumps(self.assigned))
            return CommandResult(1, "")

    def test_a_missing_grant_is_reported_before_the_run(self, settled, inventory):
        runner = self._Gateway(assigned=[])
        codes = {f["code"] for f in preflight(self._plan(settled), inventory, runner=runner)}
        assert "foundryRoleMissing" in codes

    def test_a_grant_that_is_there_is_not_reported(self, settled, inventory):
        runner = self._Gateway(assigned=[f"/subscriptions/s/providers/Microsoft.Authorization"
                                         f"/roleDefinitions/{self.ROLE}"])
        codes = {f["code"] for f in preflight(self._plan(settled), inventory, runner=runner)}
        assert "foundryRoleMissing" not in codes

    def test_a_different_role_does_not_count(self, settled, inventory):
        runner = self._Gateway(assigned=["/subscriptions/s/providers/Microsoft.Authorization"
                                         "/roleDefinitions/00000000-0000-0000-0000-000000000000"])
        finding = next(f for f in preflight(self._plan(settled), inventory, runner=runner)
                       if f["code"] == "foundryRoleMissing")
        assert "aif" in finding["message"]
        assert "fails at runtime" in finding["remedy"]

    def test_no_gateway_yet_is_not_a_missing_grant(self, settled, inventory):
        """Before the identity phase there is no principal to grant anything to."""
        class _Absent:
            def __call__(self, argv, _payload=None):
                return CommandResult(1, "")

        codes = {f["code"] for f in preflight(self._plan(settled), inventory, runner=_Absent())}
        assert "foundryRoleMissing" not in codes

    def test_a_read_that_failed_is_not_a_missing_grant(self, settled, inventory):
        """Reporting it as absent sends someone to re-create a grant that is there."""
        class _Denied(self._Gateway):
            def __call__(self, argv, _payload=None):
                if argv[:4] == ["az", "role", "assignment", "list"]:
                    return CommandResult(1, "", "AuthorizationFailed")
                return super().__call__(argv, _payload)

        codes = {f["code"] for f in preflight(self._plan(settled), inventory,
                                              runner=_Denied(assigned=[]))}
        assert "foundryRoleMissing" not in codes


class TestThePrerequisiteNoteSaysWhereTheRunIs:
    """Acknowledging one used to change nothing the operator could see.

    A live run granted the Foundry role, read it back, recorded it -- and the
    next preflight printed the same three ids as the one before it. The only
    way to establish that the flag had done anything was to open the journal
    and look for the id. An operator working through prerequisites one at a
    time has to be able to watch the list shrink.
    """

    def _note(self, plan, inventory, acknowledged, runner=None):
        journal = new_journal(plan)
        journal["acknowledged"] = list(acknowledged)
        return next(f for f in preflight(plan, inventory, runner=runner, journal=journal)
                    if f["code"] == "prerequisites")

    def test_nothing_acknowledged_says_so(self, settled, inventory):
        note = self._note(settled, inventory, [])
        total = len(settled["prerequisites"])
        assert f"{total} step(s) outside this tool, none acknowledged yet" in note["message"]

    def test_one_acknowledged_shortens_the_outstanding_list(self, settled, inventory):
        first = settled["prerequisites"][0]["id"]
        note = self._note(settled, inventory, [first])
        total = len(settled["prerequisites"])
        assert f"{total} step(s) outside this tool, 1 acknowledged, {total - 1} outstanding" \
            in note["message"]
        outstanding = [line for line in note["message"].splitlines() if "outstanding " in line]
        assert len(outstanding) == total - 1
        assert not any(first in line for line in outstanding)

    def test_an_acknowledged_one_stays_on_the_list_marked(self, settled, inventory):
        """It is what the migration depended on; dropping it loses the record."""
        first = settled["prerequisites"][0]["id"]
        line = next(line for line in self._note(settled, inventory, [first])["message"].splitlines()
                    if first in line)
        assert line.strip().startswith("acknowledged")

    def test_all_acknowledged_reads_as_finished(self, settled, inventory):
        note = self._note(settled, inventory, [p["id"] for p in settled["prerequisites"]])
        assert "all acknowledged" in note["message"]
        assert "outstanding" not in note["message"]

    def test_an_id_from_another_plan_acknowledges_nothing_here(self, settled, inventory):
        note = self._note(settled, inventory, ["prereq:from-some-other-run"])
        assert "none acknowledged yet" in note["message"]

    def test_without_a_journal_nothing_is_claimed_as_done(self, settled, inventory):
        """`preflight` is called from elsewhere; absent state is not acknowledgement."""
        note = next(f for f in preflight(settled, inventory) if f["code"] == "prerequisites")
        assert "none acknowledged yet" in note["message"]

    def test_the_note_still_does_not_gate_writing(self, settled, inventory):
        note = self._note(settled, inventory, [])
        assert "does not gate writing" in note["remedy"]
        assert not note["blocking"]


class TestAnAcknowledgementIsAClaimAndAReadIsEvidence:
    """Where both exist, the note prints both rather than picking one.

    `prereq:foundry-rbac` is acknowledged by hand and read back by preflight,
    and the two can disagree -- a role granted on the wrong principal, or on an
    account this plan does not name. Resolving that to one word hides whichever
    half the reader needed.
    """

    ACCOUNT = ("/subscriptions/s/resourceGroups/rg/providers/Microsoft.CognitiveServices"
               "/accounts/aif")
    ROLE = "53ca6127-db72-4b80-b1b0-d745d6d5456d"

    class _Gateway:
        """An az that knows the gateway's principal and what it is granted."""

        def __init__(self, assigned, collision=False):
            self.assigned = assigned
            self.collision = collision

        def __call__(self, argv, _payload=None):
            if argv[:3] == ["az", "aigateway", "show"]:
                return CommandResult(0, "11111111-2222-3333-4444-555555555555\n")
            if argv[:4] == ["az", "role", "assignment", "list"]:
                return CommandResult(0, json.dumps(self.assigned))
            if "resource" in argv[:2]:
                if self.collision:
                    return CommandResult(0, json.dumps({"id": "/x"}))
                return CommandResult(1, "", "ResourceNotFound: was not found")
            return CommandResult(1, "")

    def _plan(self, settled):
        plan = copy.deepcopy(settled)
        plan["prerequisites"] = [
            {"id": "prereq:foundry-rbac", "owner": "azure-administrator",
             "summary": "Grant the gateway identity data-plane access",
             "commands": [{"command": "az role assignment create ...",
                           "roleDefinitionId": self.ROLE, "scope": self.ACCOUNT}]},
            {"id": "prereq:name-collision", "owner": "migrate-apim",
             "summary": "Preflight the target name"},
        ]
        return plan

    def _line(self, plan, inventory, runner, acknowledged, prereq_id):
        journal = new_journal(plan)
        journal["acknowledged"] = list(acknowledged)
        note = next(f for f in preflight(plan, inventory, runner=runner, journal=journal)
                    if f["code"] == "prerequisites")
        return note, next(line for line in note["message"].splitlines() if prereq_id in line)

    def test_an_acknowledgement_the_read_contradicts_is_marked_as_both(self, settled, inventory):
        note, line = self._line(self._plan(settled), inventory, self._Gateway(assigned=[]),
                                ["prereq:foundry-rbac"], "prereq:foundry-rbac")
        assert "CONTRADICTED" in line
        assert "acknowledged, but the role grant reads as absent" in line
        # And the remedy says which of the two to believe.
        assert "the read is the evidence" in note["remedy"]

    def test_a_read_that_agrees_is_said_as_well(self, settled, inventory):
        granted = [f"/subscriptions/s/providers/Microsoft.Authorization/roleDefinitions/{self.ROLE}"]
        _, line = self._line(self._plan(settled), inventory, self._Gateway(assigned=granted),
                             ["prereq:foundry-rbac"], "prereq:foundry-rbac")
        assert "acknowledged" in line and "CONTRADICTED" not in line
        assert "the role grant reads as present" in line

    def test_a_read_nobody_could_perform_claims_nothing(self, settled, inventory):
        """Silence is not a grant, and reporting it as one is the defect that
        made the whole check necessary."""
        class _Denied(self._Gateway):
            def __call__(self, argv, _payload=None):
                if argv[:4] == ["az", "role", "assignment", "list"]:
                    return CommandResult(1, "", "AuthorizationFailed")
                return super().__call__(argv, _payload)

        _, line = self._line(self._plan(settled), inventory, _Denied(assigned=[]),
                             ["prereq:foundry-rbac"], "prereq:foundry-rbac")
        assert "reads as" not in line

    def test_no_read_at_all_claims_nothing(self, settled, inventory):
        _, line = self._line(self._plan(settled), inventory, None, [], "prereq:foundry-rbac")
        assert "reads as" not in line

    def test_a_grant_that_is_absent_is_named_unacknowledged_too(self, settled, inventory):
        _, line = self._line(self._plan(settled), inventory, self._Gateway(assigned=[]),
                             [], "prereq:foundry-rbac")
        assert line.strip().startswith("outstanding")
        assert "the role grant reads as absent" in line

    def test_the_check_this_tool_performs_itself_is_reported_on_its_prerequisite(
        self, settled, inventory
    ):
        """`prereq:name-collision` is owned by migrate-apim, and preflight is
        where it is done. The operator should not have to match the finding to
        the prerequisite by hand."""
        _, clean = self._line(self._plan(settled), inventory, self._Gateway(assigned=[]),
                              [], "prereq:name-collision")
        assert "no Microsoft.ApiManagement/service has that name" in clean
        _, taken = self._line(self._plan(settled), inventory,
                              self._Gateway(assigned=[], collision=True), [],
                              "prereq:name-collision")
        assert "a Microsoft.ApiManagement/service has that name" in taken

    def test_a_collision_check_that_failed_claims_nothing(self, settled, inventory):
        class _Denied(self._Gateway):
            def __call__(self, argv, _payload=None):
                if "resource" in argv[:2]:
                    return CommandResult(1, "", "AuthorizationFailed")
                return super().__call__(argv, _payload)

        _, line = self._line(self._plan(settled), inventory, _Denied(assigned=[]), [],
                             "prereq:name-collision")
        assert "that name" not in line


class TestAcknowledgeIsNotAModeOfPreflight:
    """`--acknowledge` recorded nothing unless `--preflight` came with it.

    Lab 17 documents the workaround -- "always add --preflight" -- which is the
    shape of a flag that silently does nothing. An acknowledgement is state,
    not a mode, so it is written wherever it is given.
    """

    def _run(self, plan, inventory, tmp_path, monkeypatch, *args, journal=None):
        from migrate_apim import apply as apply_mod, cli

        monkeypatch.setattr(apply_mod, "_run", lambda argv, payload=None: CommandResult(1, ""))
        plan_path, inventory_path = tmp_path / "plan.json", tmp_path / "inventory.json"
        plan_path.write_text(json.dumps(plan))
        inventory_path.write_text(json.dumps(inventory))
        journal_path = journal or tmp_path / "journal.json"
        code = cli.main(["apply", "--plan", str(plan_path), "--inventory", str(inventory_path),
                         "--journal", str(journal_path), *args])
        recorded = (json.loads(journal_path.read_text()).get("acknowledged")
                    if journal_path.exists() else None)
        return code, recorded

    def test_it_records_on_its_own(self, settled, inventory, tmp_path, monkeypatch):
        code, recorded = self._run(settled, inventory, tmp_path, monkeypatch,
                                   "--acknowledge", "prereq:caller-rbac")
        assert code == 0
        assert recorded == ["prereq:caller-rbac"]

    def test_it_says_what_landed_and_what_is_left(
        self, settled, inventory, tmp_path, monkeypatch, capsys
    ):
        self._run(settled, inventory, tmp_path, monkeypatch, "--acknowledge", "prereq:caller-rbac")
        err = capsys.readouterr().err
        assert "Acknowledged prereq:caller-rbac" in err, err
        # Named, not counted: the next thing to do is one of these.
        assert f"{len(settled['prerequisites']) - 1} prerequisite(s) still outstanding" in err, err
        assert "prereq:name-collision" in err, err

    def test_the_last_one_reads_as_the_last_one(
        self, settled, inventory, tmp_path, monkeypatch, capsys
    ):
        self._run(settled, inventory, tmp_path, monkeypatch,
                  *[arg for p in settled["prerequisites"] for arg in ("--acknowledge", p["id"])])
        assert "All prerequisites this plan raises are acknowledged." in capsys.readouterr().err

    def test_acknowledging_twice_neither_duplicates_nor_fails(
        self, settled, inventory, tmp_path, monkeypatch, capsys
    ):
        """An operator who is not sure the first one landed runs it again."""
        journal_path = tmp_path / "journal.json"
        self._run(settled, inventory, tmp_path, monkeypatch, "--acknowledge",
                  "prereq:caller-rbac", journal=journal_path)
        capsys.readouterr()
        code, recorded = self._run(settled, inventory, tmp_path, monkeypatch, "--acknowledge",
                                   "prereq:caller-rbac", journal=journal_path)
        assert code == 0
        assert recorded == ["prereq:caller-rbac"]
        assert "Already acknowledged prereq:caller-rbac" in capsys.readouterr().err

    def test_an_id_this_plan_does_not_raise_is_refused(
        self, settled, inventory, tmp_path, monkeypatch, capsys
    ):
        """A typo recorded is an acknowledgement of nothing, and leaves the real
        prerequisite outstanding while the operator believes it is recorded."""
        code, recorded = self._run(settled, inventory, tmp_path, monkeypatch,
                                   "--acknowledge", "prereq:caller-rbacc")
        assert code == 2
        assert not recorded
        err = capsys.readouterr().err
        assert "raises no such prerequisite" in err, err
        # With the ones it does raise, so the next attempt can be right.
        assert "prereq:caller-rbac" in err, err

    def test_an_unknown_id_stops_the_run_before_it_writes(
        self, settled, inventory, tmp_path, monkeypatch, capsys
    ):
        code, _ = self._run(settled, inventory, tmp_path, monkeypatch, "--phase", "gateway",
                            "--acknowledge", "prereq:nope")
        assert code == 2
        assert "Phase gateway" not in capsys.readouterr().err

    def test_it_still_records_alongside_a_phase(self, settled, inventory, tmp_path, monkeypatch):
        code, recorded = self._run(settled, inventory, tmp_path, monkeypatch, "--next-phase",
                                   "--acknowledge", "prereq:caller-rbac")
        assert recorded == ["prereq:caller-rbac"], code

    def test_a_journal_from_before_this_field_still_loads(
        self, settled, inventory, tmp_path, monkeypatch
    ):
        journal_path = tmp_path / "journal.json"
        journal = new_journal(settled)
        del journal["acknowledged"]
        journal_path.write_text(json.dumps(journal))
        code, recorded = self._run(settled, inventory, tmp_path, monkeypatch, "--acknowledge",
                                   "prereq:caller-rbac", journal=journal_path)
        assert (code, recorded) == (0, ["prereq:caller-rbac"])

    def test_the_preflight_that_follows_reflects_it(
        self, settled, inventory, tmp_path, monkeypatch, capsys
    ):
        """The point of recording before the checks run: one command shows both
        the acknowledgement landing and the list it shortened."""
        self._run(settled, inventory, tmp_path, monkeypatch, "--preflight",
                  "--acknowledge", "prereq:caller-rbac")
        err = capsys.readouterr().err
        assert "1 acknowledged" in err, err
        assert "acknowledged  [azure-administrator] prereq:caller-rbac" in err, err


class TestTheClosingLinesNameWhatIsStillOutstanding:
    """"No phases remain" has to stop reading as "the migration is done"."""

    def test_an_unacknowledged_prerequisite_is_named(self, settled):
        journal = new_journal(settled)
        closing = "\n".join(summary.render_verify(journal, settled))
        assert "never acknowledged" in closing, closing
        assert "does not serve traffic" in closing, closing
        for entry in settled["prerequisites"]:
            assert entry["id"] in closing

    def test_an_acknowledged_one_is_not(self, settled):
        journal = new_journal(settled)
        journal["acknowledged"] = [p["id"] for p in settled["prerequisites"]]
        closing = "\n".join(summary.render_verify(journal, settled))
        assert "never acknowledged" not in closing, closing

    def test_an_item_missing_a_fact_is_named(self, settled):
        import copy

        plan = copy.deepcopy(settled)
        plan["items"][0]["needsFact"] = {"what": "where the exporter sends", "how": "..."}
        closing = "\n".join(summary.render_verify(new_journal(plan), plan))
        assert "settled without the fact" in closing, closing
        assert "where the exporter sends" in closing, closing
        assert plan["items"][0]["id"] in closing


class TestAStepSaysWhichObjectItMeans:
    """"2/2 objects: already present" above one create command named neither.

    A step runs every object of its item, and their outcomes differ: one key
    already existed, the other was created. Joining the details and dropping
    duplicates left a line that could not be matched to either.
    """

    def test_each_outcome_carries_the_object_it_belongs_to(self, settled, inventory):
        from migrate_apim.apply import Step

        existing = {"developers": None, "master": {"name": "master"}}
        runner = _Runner(reads=existing)
        executor = Executor(settled, inventory, new_journal(settled), runner=runner,
                            execute=True, skip_rehearsal=True)
        step = executor.run_step(Step(
            item_id="item:access/subscriptions", capability_id="key.create", phase="keys",
            objects=[{"name": "master"}, {"name": "developers"}],
        ))
        assert "master: already present with the desired state" in step.detail, step.detail
        assert "developers:" in step.detail, step.detail

    def test_a_single_object_step_is_not_labelled_needlessly(self, settled, inventory):
        from migrate_apim.apply import _object_label

        assert _object_label({"modelName": "gpt-4o"}) == "gpt-4o"
        assert _object_label({"type": "ipFilter"}) == "ipFilter"
        assert _object_label({}) == ""


class TestAByteOrderMarkIsNotACorruptPlan:
    """PowerShell's `Set-Content -Encoding utf8` writes one.

    The plan is meant to be edited and the editor is whatever the operator has,
    so a round trip through the shell this tool is most often driven from came
    back rejected: "Unexpected UTF-8 BOM".
    """

    def test_a_plan_written_with_a_bom_still_loads(self, settled, tmp_path):
        from migrate_apim.cli import read_json

        path = tmp_path / "plan.json"
        path.write_text(json.dumps(settled), encoding="utf-8-sig")
        assert path.read_bytes()[:3] == b"\xef\xbb\xbf"
        assert read_json(path)["kind"] == "apimMigrationPlan"

    def test_what_this_tool_writes_still_has_none(self, settled, inventory, tmp_path, monkeypatch):
        from migrate_apim import apply as apply_mod, cli

        monkeypatch.setattr(apply_mod, "_run", lambda argv, payload=None: CommandResult(1, ""))
        plan_path, inventory_path = tmp_path / "plan.json", tmp_path / "inventory.json"
        journal_path = tmp_path / "journal.json"
        plan_path.write_text(json.dumps(settled))
        inventory_path.write_text(json.dumps(inventory))
        cli.main(["apply", "--plan", str(plan_path), "--inventory", str(inventory_path),
                  "--journal", str(journal_path), "--preflight"])
        assert not journal_path.read_bytes().startswith(b"\xef\xbb\xbf")


class TestAnOrdinaryPolicyDoesNotStopPreflight:
    """`incompleteObject` turns every hole in the planner into a hard stop,
    which is the point -- and makes a hole on a common policy cost a whole
    migration rather than one phase."""

    def _with(self, inventory, element):
        document = copy.deepcopy(inventory)
        aoai = next(d for d in document["apim"]["policies"] if d["id"] == "policy:api/aoai-api")
        aoai["elements"].append(element)
        plan = build_plan(document, CapabilityMap.load(), target=TARGET)
        for item in plan["items"]:
            if item["status"] == "needs-decision":
                item["status"] = "adapted"
                item["decision"] = item["proposal"] or "accept"
        return plan, document

    def test_validate_jwt_is_a_decision_and_not_an_object(self, inventory):
        """It becomes Entra auth and data-plane RBAC, which is not something
        `api-key create` writes. Shaped as a gateway baseline anyway, it
        produced an object with no settings on it -- so every plan carrying a
        `validate-jwt` had one the plan could not finish configuring."""
        plan, document = self._with(inventory, {
            "section": "inbound", "path": "inbound/validate-jwt[1]", "name": "validate-jwt",
            "family": "authentication", "depth": 1,
            "attributes": {"header-name": "Authorization"},
            "text": None, "expressionIds": [], "namedValueRefs": [], "childNames": [],
        })
        item = next(i for i in plan["items"]
                    if (i.get("evidence") or {}).get("element") == "validate-jwt")
        assert item["target"] == {}, "there is no object to write"
        assert item["rationale"], "and the item still says what happens instead"
        codes = {f["code"] for f in preflight(plan, document) if f["blocking"]}
        assert "incompleteObject" not in codes

    def test_a_policy_in_a_fragment_nothing_includes_does_not_either(self, inventory):
        # It governs no traffic, which is a fact about the fragment and not an
        # object the plan failed to build. Reported on its own item instead.
        document = copy.deepcopy(inventory)
        document["apim"]["policies"].append({
            "id": "policy:fragment/unused",
            "scope": {"level": "fragment", "name": "unused", "workspace": "default"},
            "stats": {"sections": ["fragment"]}, "fragmentRefs": [],
            "elements": [{
                "section": "fragment", "path": "fragment/llm-token-limit[1]",
                "name": "llm-token-limit", "family": "tokenLimit", "depth": 1,
                "attributes": {"tokens-per-minute": "7000", "counter-key": "shared"},
                "text": None, "expressionIds": [], "namedValueRefs": [], "childNames": [],
            }],
        })
        # Two objects, as the collector emits: the APIM policyFragments resource
        # the rules select, and the policy document holding its body.
        document["apim"]["policyFragments"].append({
            "id": "policyFragment:unused", "name": "unused", "workspace": "default",
            "description": None, "policyId": "policy:fragment/unused",
            "elementCount": 1, "parseError": None,
        })
        plan = build_plan(document, CapabilityMap.load(), target=TARGET)
        for item in plan["items"]:
            if item["status"] == "needs-decision":
                item["status"] = "adapted"
                item["decision"] = item["proposal"] or "accept"
        codes = {f["code"] for f in preflight(plan, document) if f["blocking"]}
        assert "incompleteObject" not in codes
        assert next(i for i in plan["items"]
                    if i["source"]["assetKind"] == "policyFragment"
                    and i["source"]["aspect"] == "unused")


class TestAModelWithNoRoutesIsNotRegisteredOnADefault:
    """`model create` without `--supported-endpoints` takes the gateway default.

    So omitting the flag is not "no routes", it is "whichever route the gateway
    picks" -- which registered models nothing established could serve. The
    planner no longer builds such an object; this refuses to execute one.
    """

    def test_building_the_step_refuses_rather_than_omitting_the_flag(self, inventory, settled):
        from migrate_apim.apply import _model_create
        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        with pytest.raises(ApplyError) as caught:
            _model_create(executor, None, {"name": "decision-1", "providerName": "p",
                                           "supportedEndpoints": []})
        assert "no supported endpoints" in str(caught.value)
        assert "default" in str(caught.value)

    def test_a_model_with_routes_still_passes_them(self, inventory, settled):
        from migrate_apim.apply import _model_create
        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        argv, _ = _model_create(executor, None, {
            "name": "gpt-5", "displayName": "gpt-5", "providerName": "p",
            "supportedEndpoints": ["/openai/v1/chat/completions", "/openai/v1/responses"],
        })
        joined = " ".join(argv)
        assert "--supported-endpoints /openai/v1/chat/completions /openai/v1/responses" in joined


class TestPreflightSaysWhenTheCliWasNeverAsked:
    """A declared capability table is a claim about the catalog, not the host.

    `--probe-cli` is opt-in, apply never probes, and SKILL.md does not mention
    it, so nothing told anyone the reconciliation existed. A command the
    catalog declares and the installed extension lacks then surfaced as a
    failed step mid-apply.
    """

    def codes(self, findings):
        return {f["code"] for f in findings}

    def test_an_unprobed_plan_is_noted(self, inventory, settled):
        findings = preflight(settled, inventory)
        assert "capabilitiesNotProbed" in self.codes(findings)

    def test_it_does_not_block(self, inventory, settled):
        note = next(f for f in preflight(settled, inventory)
                    if f["code"] == "capabilitiesNotProbed")
        assert note["blocking"] is False
        assert "--probe-cli" in note["remedy"]

    def test_a_probed_plan_is_not_noted(self, inventory, settled):
        probed = copy.deepcopy(settled)
        probed["target"]["capabilities"]["probed"] = True
        assert "capabilitiesNotProbed" not in self.codes(preflight(probed, inventory))


class TestNothingIsCreatedWithoutTheTitleTheServiceRequires:
    """`displayName` is required on a provider and on a model.

    Neither `model-provider create` nor `model create` marks `--display-name`
    required, so both argvs built without it and both were rejected by the
    service with `(ValidationError) The displayName property is required` --
    which made the providers and models phases impossible to complete, every
    object, every run.
    """

    def _argv_for(self, settled, inventory, capability):
        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        steps = [s for s in executor.run_phase(PHASE_FOR_CAPABILITY[capability])
                 if s.capability_id == capability]
        assert steps
        return [cmd for s in steps for cmd in s.commands]

    def _titles(self, argvs):
        return {argv[argv.index("--display-name") + 1]
                for argv in argvs if "--display-name" in argv}

    def test_every_provider_is_created_with_a_title(self, settled, inventory):
        argvs = self._argv_for(settled, inventory, "provider.create")
        for argv in argvs:
            assert "--display-name" in argv, " ".join(argv)
        # The backend APIM names, not the workspace-qualified registration name.
        assert "aoai-east" in self._titles(argvs)

    def test_every_model_is_created_with_a_title(self, settled, inventory):
        argvs = self._argv_for(settled, inventory, "model.create")
        for argv in argvs:
            assert "--display-name" in argv, " ".join(argv)
        assert "gpt-5" in self._titles(argvs)

    def test_building_a_provider_without_one_refuses_rather_than_omitting_the_flag(
        self, inventory, settled
    ):
        from migrate_apim.apply import _provider_create
        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        with pytest.raises(ApplyError) as caught:
            _provider_create(executor, None, {"name": "aoai-east", "kind": "Foundry",
                                              "foundry": {"endpoint": "https://x"}})
        assert "displayName property is required" in str(caught.value)
        assert "aoai-east" in str(caught.value)

    def test_building_a_model_without_one_refuses_too(self, inventory, settled):
        from migrate_apim.apply import _model_create
        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        with pytest.raises(ApplyError) as caught:
            _model_create(executor, None, {
                "name": "gpt-5", "providerName": "p",
                "supportedEndpoints": ["/openai/v1/chat/completions"],
            })
        assert "displayName property is required" in str(caught.value)

    def test_a_blank_title_is_no_title(self, inventory, settled):
        # The service rejects an empty string the same way it rejects an absent
        # field, so reading one as "supplied" only moves the failure to Azure.
        from migrate_apim.apply import _provider_create
        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        with pytest.raises(ApplyError):
            _provider_create(executor, None, {"name": "aoai-east", "displayName": "  ",
                                              "kind": "Foundry", "foundry": {}})

    def test_a_refused_provider_writes_no_settings_file(self, inventory, settled):
        # Refused before the settings are written, like a model short of its
        # routes: a step that cannot be built leaves no temp file behind, and
        # the file holds a credential often enough for that to matter.
        from migrate_apim.apply import _provider_create
        executor = Executor(settled, inventory, new_journal(settled), runner=_Runner())
        written = []
        executor._json_file = lambda payload: written.append(payload) or "/tmp/never"
        with pytest.raises(ApplyError):
            _provider_create(executor, None, {"name": "aoai-east", "kind": "Foundry",
                                              "foundry": {"endpoint": "https://x"}})
        assert written == []


class TestAPlaceholderCannotReachAWrite:
    """A `$`-prefixed key is a value this tool meant to supply and did not.

    `$fromExport` is the one that shipped: every tool server projected from a
    REST API carried `specSource: {"type": "url", "$fromExport": "<api>"}`, a
    marker nothing in `apply` resolves, so the literal would have gone to Azure
    and failed the write after the operator had already approved the phase.

    It is still refused, and that is the point of keeping these: the planner
    now writes `$openApiFromExport`, which carries the ARM read that answers
    it, where `$fromExport` carried only an API name. A plan written by the
    release that shipped the old marker therefore fails closed instead of
    half-resolving -- as does one edited by hand, and the next marker somebody
    adds without wiring up its resolution.
    """

    ENDPOINTS = [{
        "kind": "openApi",
        "required": True,
        "namespace": "orders-mcp",
        "openApi": {"specSource": {"type": "url", "$fromExport": "orders-rest"}},
    }]

    def _executor(self, settled, inventory, **kwargs):
        return Executor(settled, inventory, new_journal(settled),
                        runner=kwargs.pop("runner", _Runner()), **kwargs)

    def test_the_payload_is_refused_before_it_is_written_out(self, settled, inventory):
        executor = self._executor(settled, inventory, execute=True, skip_rehearsal=True,
                                  arm_client=_Vault("unused"))
        with pytest.raises(ApplyError) as raised:
            executor._json_file({"endpoints": self.ENDPOINTS})
        assert "$fromExport" in str(raised.value)
        assert "plannerGap" in str(raised.value), "the message has to say where to look"

    def test_a_rehearsal_refuses_it_too(self, settled, inventory):
        # The rehearsal is the gate a phase is approved from, so it is the last
        # moment the operator can act on this rather than read about it.
        executor = self._executor(settled, inventory)
        with pytest.raises(ApplyError):
            executor._json_file({"endpoints": self.ENDPOINTS})

    def test_the_step_fails_instead_of_calling_az(self, settled, inventory):
        from migrate_apim.apply import Step

        runner = _Runner()
        executor = self._executor(settled, inventory, runner=runner,
                                  execute=True, skip_rehearsal=True)
        step = Step(item_id="item:mcp/orders-mcp/registration", capability_id="mcp.create",
                    phase="toolServers",
                    objects=[{"name": "orders-mcp", "endpoints": self.ENDPOINTS}])
        executor.run_step(step)
        assert step.status == "failed"
        assert "$fromExport" in step.detail
        assert not [argv for argv in runner.calls if "create" in argv], \
            "a write was attempted carrying a placeholder"

    def test_a_credential_reference_is_still_resolved(self, settled, inventory):
        # The guard sits beside the resolvers and must not swallow one.
        from pathlib import Path

        executor = self._executor(settled, inventory, execute=True, skip_rehearsal=True,
                                  arm_client=_Vault("sk-ant-resolvedAndWrittenToTheFile"))
        path = executor._json_file({"apiKey": {
            "value": {"$secretRef": "secret:namedValue/finance/claude-key"}}})
        try:
            assert "sk-ant-resolvedAndWrittenToTheFile" in Path(path).read_text()
        finally:
            Path(path).unlink()


# The document a fake APIM exports, and the link it is exported to. The link
# shape is the one the service's own example shows: a storage blob with the
# SAS token in the query string, which is why nothing of ours is ever sent to
# it and why it is in no error message.
SPEC = {
    "openapi": "3.0.1",
    "info": {"title": "orders", "version": "1.0"},
    "servers": [{"url": "https://apim-demo.azure-api.net/orders-rest"}],
    "paths": {"/orders": {"get": {"operationId": "list_orders", "responses": {"200": {}}}}},
}
EXPORT_LINK = "https://apimgmtst0000.blob.core.windows.net/api-export/orders.json?sig=REDACTED"


class _Export:
    """An ARM that performs the APIM export the recipe asks for."""

    endpoint = "https://management.azure.com"

    def __init__(self, link=EXPORT_LINK, status=200):
        self.link, self.status = link, status
        self.urls: list[str] = []
        self.accepts: list[str | None] = []

    def request(self, _method, url, **kwargs):
        from migrate_apim.arm import ArmResponse

        self.urls.append(url)
        self.accepts.append(kwargs.get("accept"))
        # The shape a live 2025-09-01-preview export answers with: `link` at the
        # top level. The published spec describes `ApiExportResult.value.link`
        # and this fake was built from it, which is exactly how the executor
        # came to read `$.value.link` and fail a successful export. Pinned from
        # a real run against a BasicV2 instance.
        body = {"link": self.link} if self.link else {}
        return ArmResponse(self.status, body, json.dumps(body))


class TestTheRestContractIsExportedAtApplyTime:
    """A tool server projected from a REST API is registered as that contract.

    None of it has been run against a live APIM: no instance migrated so far
    had a tool-projected server, so what is pinned here is the shape, the
    bounds and the failure modes -- not that the service answers this way.
    """

    MARKER = {
        "apiName": "orders-rest",
        "apiId": "api:orders-rest",
        "url": ("https://management.azure.com/subscriptions/s/resourceGroups/rg/providers/"
                "Microsoft.ApiManagement/service/apim-demo/apis/orders-rest"
                "?api-version=2025-09-01-preview&export=true&format=openapi%2Bjson-link"),
        "valuePath": "$.link",
    }

    def _endpoints(self, marker=None):
        from migrate_apim.apply import OPENAPI_MARKER

        return [{
            "kind": "openApi", "required": True, "namespace": "orders-mcp",
            "openApi": {"specSource": {OPENAPI_MARKER: marker or self.MARKER}},
        }]

    def _executor(self, settled, inventory, arm=None, **kwargs):
        kwargs.setdefault("execute", True)
        kwargs.setdefault("skip_rehearsal", True)
        return Executor(settled, inventory, new_journal(settled),
                        runner=kwargs.pop("runner", _Runner()), arm_client=arm, **kwargs)

    def _written(self, executor, endpoints=None):
        from pathlib import Path

        path = executor._json_file(endpoints or self._endpoints())
        try:
            return json.loads(Path(path).read_text())
        finally:
            Path(path).unlink()

    def _fetches(self, monkeypatch, body=None):
        """Stand in for the one request that leaves the management plane."""
        from migrate_apim import apply as apply_mod

        asked: list[str] = []

        def fetch(url, **_kwargs):
            asked.append(url)
            return json.dumps(body if body is not None else SPEC).encode("utf-8")

        monkeypatch.setattr(apply_mod.arm_mod, "fetch_document", fetch)
        return asked

    def test_the_contract_is_sent_inline_and_the_link_is_not(
        self, settled, inventory, monkeypatch,
    ):
        """The link is a five-minute SAS URI, so a `specSource` of `{"type":
        "url"}` would persist a credential and point the gateway at an address
        that has expired by the time it reads it."""
        import base64

        asked = self._fetches(monkeypatch)
        arm = _Export()
        written = self._written(self._executor(settled, inventory, arm))
        source = written[0]["openApi"]["specSource"]
        assert source["type"] == "inline"
        assert json.loads(base64.b64decode(source["contentBase64"]).decode("utf-8")) == SPEC
        assert arm.urls == [self.MARKER["url"]], "the export is the read the plan named"
        assert asked == [EXPORT_LINK]
        assert EXPORT_LINK not in json.dumps(written), "the link must not be persisted"

    def test_a_rehearsal_exports_nothing(self, settled, inventory, monkeypatch):
        """A dry run costs no request and reads back no credential."""
        asked = self._fetches(monkeypatch)
        arm = _Export()
        written = self._written(
            self._executor(settled, inventory, arm, execute=False, skip_rehearsal=False)
        )
        assert written[0]["openApi"]["specSource"]["contentBase64"] == "<exported at apply time>"
        assert arm.urls == [] and asked == []

    def test_the_management_token_goes_to_arm_and_nowhere_else(
        self, settled, inventory, monkeypatch,
    ):
        """The URL is read out of the plan, which is a file somebody edits.

        `ArmClient` attaches the operator's bearer token to whatever it is
        given, so an unchecked URL in an approved step would hand that token to
        another host.
        """
        asked = self._fetches(monkeypatch)
        arm = _Export()
        marker = {**self.MARKER, "url": "https://evil.example/apis/orders-rest?export=true"}
        with pytest.raises(ApplyError) as raised:
            self._written(self._executor(settled, inventory, arm), self._endpoints(marker))
        assert "evil.example" in str(raised.value)
        assert "management token" in str(raised.value)
        assert arm.urls == [] and asked == [], "nothing was sent before the check"

    def test_an_export_that_returns_no_link_fails_the_step_and_says_so(
        self, settled, inventory, monkeypatch,
    ):
        self._fetches(monkeypatch)
        with pytest.raises(ApplyError) as raised:
            self._written(self._executor(settled, inventory, _Export(link=None)))
        assert "answered without a link at $.link" in str(raised.value)

    def test_the_link_is_read_where_the_recipe_says_it_is(
        self, settled, inventory, monkeypatch,
    ):
        """The recorded `valuePath`, not a path this file happens to believe in.

        Reading `$.value.link` instead -- the shape the published spec
        documents -- failed every real export, because the preview this tool
        pins answers `{"link": ...}` flat. The recipe is the one statement of
        where the answer lives, so the executor reads it rather than agreeing
        with the collector by coincidence.
        """
        fetched = self._fetches(monkeypatch)
        self._written(self._executor(settled, inventory, _Export()))
        assert fetched == [EXPORT_LINK], "the flat link was found and fetched"

    def test_the_export_does_not_ask_for_application_json(
        self, settled, inventory, monkeypatch,
    ):
        """ARM performs the export only when the request does not ask for JSON.

        With `Accept: application/json` -- this client's default -- ARM ignores
        `export=true` and answers the plain API resource, with no link in it at
        all. Observed against a live BasicV2 instance: the same URL returns
        `id, name, properties, type` for `application/json`, `{"link": ...}`
        for `*/*`, and the `value.link` wrapper when Accept is omitted. The
        first live export failed on exactly this and read as a missing link.
        """
        self._fetches(monkeypatch)
        arm = _Export()
        self._written(self._executor(settled, inventory, arm))
        assert arm.accepts == ["*/*"], "the export asked for anything but JSON"

    @pytest.mark.parametrize("document, said", [
        ({"swagger": "2.0", "paths": {}}, "Swagger 2.0"),
        ({"openapi": "3.0.1", "paths": {}}, "no absolute `servers[].url`"),
        ({"openapi": "3.0.1", "servers": [{"url": "/orders"}]}, "no absolute `servers[].url`"),
    ])
    def test_a_document_the_target_cannot_take_is_refused(
        self, settled, inventory, monkeypatch, document, said,
    ):
        """Refused and not repaired. Which host the tools should be called at
        -- APIM's gateway, which keeps the REST API's policies, or the backend
        behind it, which does not -- is a migration decision, and a server URL
        this tool filled in would be a guess at it."""
        self._fetches(monkeypatch, document)
        with pytest.raises(ApplyError) as raised:
            self._written(self._executor(settled, inventory, _Export()))
        assert said in str(raised.value)
        assert EXPORT_LINK not in str(raised.value), "an error must not quote the link"

    def test_a_server_with_no_source_is_not_created(self, settled, inventory):
        """`mcp create` requires at least one source. The plan knows why there
        is none and the CLI does not, so the refusal is said here."""
        from migrate_apim.apply import Step

        runner = _Runner()
        executor = self._executor(settled, inventory, runner=runner)
        step = Step(item_id="item:mcp/orders-mcp/registration", capability_id="mcp.create",
                    phase="toolServers",
                    objects=[{"name": "orders-mcp", "endpoints": [],
                              "configurationComplete": False,
                              "incompleteReason": "`orders-rest` is a graphql-typed API"}])
        executor.run_step(step)
        assert step.status == "failed"
        assert "graphql-typed" in step.detail
        assert not [argv for argv in runner.calls if "create" in argv]

    def test_the_contract_is_not_compared_against_a_read(self, settled, inventory):
        """The service stores the tools it derived from the document, not the
        document, and `mcp update` is documented as merging a `contentBase64`
        left out of a payload the way it merges a stored secret. Compared, it
        would fail every tool server this tool builds from a REST API.

        The read shape here is a plausible one and not an observed one: no live
        gateway has yet been given an `openApi` source by this tool.
        """
        from migrate_apim.apply import Step

        read = {"name": "orders-mcp", "properties": {"provisioningState": "Succeeded",
                "endpoints": [{"id": "<generated>", "kind": "openApi", "mode": "failClosed",
                               "namespace": "orders-mcp",
                               "openApi": {"specSource": {"type": "inline"}}}]}}
        executor = self._executor(settled, inventory, runner=_Runner(reads={"orders-mcp": read}))
        step = Step(item_id="item:mcp/orders-mcp/registration", capability_id="mcp.create",
                    phase="toolServers",
                    objects=[{"name": "orders-mcp", "endpoints": self._endpoints()}])
        executor.run_step(step)
        assert step.status == "verified", step.detail
        assert "OpenAPI contract is write-only" in step.detail
