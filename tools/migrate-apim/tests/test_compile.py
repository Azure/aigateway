"""What the compiler has to catch.

Most of these fixtures are not hypothetical. `mcp import` and
`model-provider import --foundry` are the two capabilities that shipped in the
b30 catalog and passed every test in this suite, because the offline probe
answers whatever the fake says. The dead-rule cases are the shapes that were
sitting in rules.json. A compiler nobody has watched fail is not worth trusting,
so each check is exercised against the defect it exists for.
"""

import contextlib
import copy
import json

import pytest

from migrate_apim import compile, dispatch
from migrate_apim import plan as plan_mod
from migrate_apim.capability import CAPABILITIES_DIR, DEFAULT_CATALOG
from migrate_apim.compile import compile_contract, find_surface


@pytest.fixture(scope="module")
def shipped():
    catalog = json.loads((CAPABILITIES_DIR / DEFAULT_CATALOG).read_text(encoding="utf-8"))
    rules = json.loads((CAPABILITIES_DIR / "rules.json").read_text(encoding="utf-8"))
    surface = json.loads(find_surface(catalog).read_text(encoding="utf-8"))
    return catalog, rules, surface


@pytest.fixture
def compile_with(tmp_path, shipped):
    """Compile a variation on the shipped contract, and return its diagnostics."""
    def run(*, catalog=None, rules=None, surface=None, newest_release=None):
        base_catalog, base_rules, base_surface = shipped
        catalog = catalog if catalog is not None else base_catalog
        rules = rules if rules is not None else base_rules
        surface = surface if surface is not None else base_surface
        version = (catalog.get("cliEvidence") or {}).get("documentedVersion")
        paths = {}
        for name, payload in (
            (f"aigateway-{version}.json", catalog),
            ("rules.json", rules),
            (f"cli-surface-{version}.json", surface),
        ):
            path = tmp_path / name
            path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            paths[name] = path
        return compile_contract(
            paths[f"aigateway-{version}.json"],
            paths["rules.json"],
            paths[f"cli-surface-{version}.json"],
            newest_release=newest_release,
        )
    return run


def codes(result):
    return {d.check for d in result.errors}


def one_newer(version: str) -> str:
    """A release after this one, derived rather than written down.

    A literal here is the same trap as a literal in the catalog: it is newer
    than today's pin and older than tomorrow's, so the case it was meant to
    exercise quietly stops firing on the first adoption.
    """
    head, _, beta = version.rpartition("b")
    return f"{head}b{int(beta) + 1}"


class TestTheShippedContractCompiles:
    def test_it_has_no_errors(self, compile_with):
        result = compile_with()
        assert result.errors == [], "\n".join(str(d) for d in result.errors)

    def test_the_real_catalog_and_rules_compile_in_place(self):
        catalog_path = CAPABILITIES_DIR / DEFAULT_CATALOG
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        result = compile_contract(
            catalog_path, CAPABILITIES_DIR / "rules.json", find_surface(catalog),
        )
        assert result.errors == [], "\n".join(str(d) for d in result.errors)


class TestCommandsThatCannotBeExecuted:
    """The b30 defects, as they shipped."""

    def test_a_command_in_no_release_is_caught(self, compile_with, shipped):
        catalog = copy.deepcopy(shipped[0])
        catalog["capabilities"].append({
            "id": "mcp.import", "command": ["mcp", "import"], "read": ["mcp", "show"],
            "kind": "create", "options": ["sources"], "required": ["sources"],
            "approvalClass": "consequential", "limitations": [],
        })
        result = compile_with(catalog=catalog)
        assert "command-exists" in codes(result)
        assert any("mcp import" in str(d) for d in result.errors)

    def test_a_misspelled_required_flag_is_caught(self, compile_with, shipped):
        catalog = copy.deepcopy(shipped[0])
        for capability in catalog["capabilities"]:
            if capability["id"] == "provider.import":
                capability["options"] = ["foundry"]
                capability["required"] = ["foundry"]
        result = compile_with(catalog=catalog)
        assert "required-option-exists" in codes(result)
        assert any("--foundry" in str(d) for d in result.errors)

    def test_a_required_option_it_does_not_declare_is_caught(self, compile_with, shipped):
        catalog = copy.deepcopy(shipped[0])
        catalog["capabilities"][0]["required"] = ["not-in-options"]
        assert "required-subset-of-options" in codes(compile_with(catalog=catalog))


class TestRulesThatCannotBeApplied:
    def test_a_rule_no_site_selects_is_caught(self, compile_with, shipped):
        rules = copy.deepcopy(shipped[1])
        rules["assets"].append({
            "selects": "apim.modelApis[]", "where": {"modelsStatus": ["resolved"]},
            "verdict": "native", "capabilityId": "model.create",
        })
        result = compile_with(rules=rules)
        assert "rule-reachable" in codes(result)

    def test_an_invented_match_key_is_caught(self, compile_with, shipped):
        # A key no collector emits. The rule looks plausible and selects nothing.
        rules = copy.deepcopy(shipped[1])
        rules["assets"].append({
            "selects": "apim.apis[]", "where": {"isPartOfBulkImportable": True},
            "verdict": "native", "capabilityId": "mcp.create",
        })
        assert "rule-reachable" in codes(compile_with(rules=rules))

    def test_a_match_value_outside_the_vocabulary_is_caught(self, compile_with, shipped):
        rules = copy.deepcopy(shipped[1])
        rules["assets"].append({
            "selects": "apim.apis[]", "where": {"type": "mcp", "pattern": "notAPattern"},
            "verdict": "native", "capabilityId": "mcp.create",
        })
        assert "match-value-known" in codes(compile_with(rules=rules))

    def test_a_rule_naming_an_absent_capability_is_caught(self, compile_with, shipped):
        rules = copy.deepcopy(shipped[1])
        rules["assets"][0] = {**rules["assets"][0], "capabilityId": "mcp.teleport"}
        assert "rule-capability-exists" in codes(compile_with(rules=rules))

    def test_two_rules_a_site_cannot_tell_apart_are_fine(self, compile_with, shipped):
        """What used to be an error is now the model.

        Selection was first-match, so a second rule a site could not tell from
        the first was dead data. Every applicable rule applies now, so two
        alike rules are two contributions -- and the shipped file already holds
        pairs that overlap on purpose.
        """
        rules = copy.deepcopy(shipped[1])
        first = next(r for r in rules["assets"] if (r.get("where") or {}).get("pattern"))
        rules["assets"].append({**copy.deepcopy(first), "id": "assets/duplicate"})
        assert "rule-unique" not in codes(compile_with(rules=rules))
        assert "rule-combination" not in codes(compile_with(rules=rules))

    def test_two_rules_naming_different_capabilities_for_one_subject_are_caught(
        self, compile_with, shipped
    ):
        """A sum the combination cannot make. `capabilityId` names the command
        that builds the object and a subject has one, so two rules naming
        different ones is a contradiction -- combining would take the first and
        the other would never be built."""
        rules = copy.deepcopy(shipped[1])
        first = next(r for r in rules["assets"] if (r.get("where") or {}).get("pattern"))
        rules["assets"].append({**copy.deepcopy(first), "id": "assets/rival",
                                "capabilityId": "alias.create"})
        [diagnostic] = [d for d in compile_with(rules=rules).errors
                        if d.check == "rule-combination"]
        assert "capabilityId" in diagnostic.message

    def test_two_rules_naming_different_targets_for_one_subject_are_caught(
        self, compile_with, shipped
    ):
        rules = copy.deepcopy(shipped[1])
        first = next(r for r in rules["policies"]
                     if (r.get("where") or {}).get("name") == ["ip-filter"])
        rules["policies"].append({**copy.deepcopy(first), "id": "policies/rival",
                                  "target": "somethingElse"})
        [diagnostic] = [d for d in compile_with(rules=rules).errors
                        if d.check == "rule-combination"]
        assert "target" in diagnostic.message

    def test_a_proposal_the_union_does_not_offer_is_caught(self, compile_with, shipped):
        """A proposal can be one of its own rule's options and still not survive
        the merge, which is the kind of thing only the combined view sees."""
        rules = copy.deepcopy(shipped[1])
        first = next(r for r in rules["policies"]
                     if (r.get("where") or {}).get("name") == ["ip-filter"])
        rules["policies"].append({
            **copy.deepcopy(first), "id": "policies/rival", "target": None,
            "verdict": "gap", "answer": "choose", "proposal": "teleport",
            "options": ["retain-in-apim"],
        })
        [diagnostic] = [d for d in compile_with(rules=rules).errors
                        if d.check == "rule-combination" and "propose" in d.message]
        assert "teleport" in diagnostic.message

    def test_the_shipped_rules_combine_cleanly(self, compile_with):
        assert "rule-combination" not in codes(compile_with())

    def test_a_partial_rule_without_options_is_caught(self, compile_with, shipped):
        rules = copy.deepcopy(shipped[1])
        rules["structural"].append(
            {"selects": "apim.subscriptions", "verdict": "partial"})
        assert "partial-needs-options" in codes(compile_with(rules=rules))

    def test_a_proposal_that_is_not_an_option_is_caught(self, compile_with, shipped):
        rules = copy.deepcopy(shipped[1])
        rule = next(r for r in rules["assets"] if r.get("verdict") == "partial")
        rule["proposal"] = "something-else"
        assert "proposal-is-an-option" in codes(compile_with(rules=rules))


class TestServiceOnlyEntriesAreEvidenced:
    """What the planner reads from `serviceOnly` has to hold up, whatever the release lists."""

    ENTRY = {
        "id": "test-service-only", "property": "aliases.properties.example",
        "summary": "A capability the CLI cannot author.", "values": ["a"],
        "cliGap": "No flag.", "evidence": "Probed.", "authoring": "armOnly",
    }

    def _compile(self, compile_with, shipped, *entries, unsupported=None):
        catalog = copy.deepcopy(shipped[0])
        catalog["serviceOnly"] = [copy.deepcopy(e) for e in entries]
        if unsupported is not None:
            catalog["unsupported"] = unsupported
        return [d for d in compile_with(catalog=catalog).errors if d.check == "service-only-entry"]

    def test_a_complete_entry_passes(self, compile_with, shipped):
        assert self._compile(compile_with, shipped, self.ENTRY) == []

    @pytest.mark.parametrize("field", ["evidence", "cliGap"])
    def test_an_entry_without_its_evidence_is_caught(self, compile_with, shipped, field):
        entry = {**self.ENTRY, field: " "}
        [diagnostic] = self._compile(compile_with, shipped, entry)
        assert field in diagnostic.message

    def test_an_entry_without_authoring_is_caught(self, compile_with, shipped):
        entry = {k: v for k, v in self.ENTRY.items() if k != "authoring"}
        [diagnostic] = self._compile(compile_with, shipped, entry)
        assert "authoring" in diagnostic.message

    def test_an_entry_with_nothing_to_author_must_say_it_is_incomplete(
        self, compile_with, shipped
    ):
        entry = {k: v for k, v in self.ENTRY.items() if k != "values"}
        [diagnostic] = self._compile(compile_with, shipped, entry)
        assert "incomplete" in diagnostic.message
        assert self._compile(compile_with, shipped, {**entry, "incomplete": "shape unknown"}) == []

    def test_an_empty_incomplete_is_caught(self, compile_with, shipped):
        assert self._compile(compile_with, shipped, {**self.ENTRY, "incomplete": ""})

    def test_an_entry_also_unsupported_is_caught(self, compile_with, shipped):
        [diagnostic] = self._compile(compile_with, shipped, self.ENTRY,
                                     unsupported=[self.ENTRY["id"]])
        assert "unsupported" in diagnostic.message

    def test_a_duplicated_entry_is_caught(self, compile_with, shipped):
        assert self._compile(compile_with, shipped, self.ENTRY, self.ENTRY)


class TestTheSnapshotIsOfThisRelease:
    """The digest is the only thing joining an offline check to a real wheel."""

    def test_a_snapshot_for_another_wheel_is_caught(self, compile_with, shipped):
        surface = copy.deepcopy(shipped[2])
        surface["wheelSha256"] = "0" * 64
        result = compile_with(surface=surface)
        assert "snapshot-matches-catalog" in codes(result)

    def test_a_snapshot_for_another_version_is_caught(self, compile_with, shipped):
        surface = copy.deepcopy(shipped[2])
        surface["extensionVersion"] = "1.0.0b1"
        assert "snapshot-matches-catalog" in codes(compile_with(surface=surface))

    def test_a_missing_snapshot_is_reported_not_ignored(self, tmp_path, shipped):
        catalog, rules, _ = shipped
        catalog_path = tmp_path / f"aigateway-{catalog['cliEvidence']['documentedVersion']}.json"
        catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
        rules_path = tmp_path / "rules.json"
        rules_path.write_text(json.dumps(rules), encoding="utf-8")
        result = compile_contract(catalog_path, rules_path, tmp_path / "absent.json")
        assert not result.ok()
        assert any("azcli_aigw_export" in str(d) for d in result.errors)


class TestThePinsAgree:
    def test_a_catalog_filename_that_lies_is_caught(self, tmp_path, shipped):
        catalog, rules, surface = shipped
        wrong = tmp_path / "aigateway-1.0.0b26.json"
        wrong.write_text(json.dumps(catalog), encoding="utf-8")
        rules_path = tmp_path / "rules.json"
        rules_path.write_text(json.dumps(rules), encoding="utf-8")
        surface_path = tmp_path / "surface.json"
        surface_path.write_text(json.dumps(surface), encoding="utf-8")
        result = compile_contract(wrong, rules_path, surface_path)
        assert "catalog-filename" in codes(result)

    def test_rules_targeting_another_catalog_are_caught(self, compile_with, shipped):
        rules = copy.deepcopy(shipped[1])
        rules["targetCapabilities"] = "aigateway-1.0.0b26"
        assert "rules-target-catalog" in codes(compile_with(rules=rules))


class TestTheShapesAreClosed:
    """`additionalProperties: false` is the cheapest guard against an invented key."""

    def test_an_unknown_rule_field_is_rejected(self, compile_with, shipped):
        rules = copy.deepcopy(shipped[1])
        rules["assets"][0] = {**rules["assets"][0], "blockingWhenever": True}
        assert "schema" in codes(compile_with(rules=rules))

    def test_an_unknown_match_key_is_rejected_at_the_shape_level(self, compile_with, shipped):
        # The same defect as test_an_invented_match_key_is_caught, one layer out:
        # the schema rejects it before reachability has to reason about it.
        rules = copy.deepcopy(shipped[1])
        rules["assets"][0].setdefault("where", {})["isPartOfBulkImportable"] = True
        assert "schema" in codes(compile_with(rules=rules))

    def test_an_unknown_capability_field_is_rejected(self, compile_with, shipped):
        catalog = copy.deepcopy(shipped[0])
        catalog["capabilities"][0]["sources"] = ["x"]
        assert "schema" in codes(compile_with(catalog=catalog))

    def test_a_digest_that_is_not_one_is_rejected(self, compile_with, shipped):
        catalog = copy.deepcopy(shipped[0])
        catalog["cliEvidence"]["wheelSha256"] = "not-a-digest"
        assert "schema" in codes(compile_with(catalog=catalog))

    def test_the_rich_option_shape_is_accepted(self, compile_with, shipped):
        # The telemetry rule carries {value, consequence} options rather than
        # bare strings; both shapes are legitimate.
        rules = copy.deepcopy(shipped[1])
        rule = next(r for r in rules["structural"]
                    if r["selects"] == plan_mod.STRUCTURAL_TELEMETRY.selects)
        assert any(isinstance(option, dict) for option in rule["options"])
        assert "schema" not in codes(compile_with(rules=rules))

    def test_an_asset_rule_matching_on_nothing_is_rejected(self, compile_with, shipped):
        # Reachability cannot catch this one: an empty match is a subset of
        # every site's keys, so every site governs it -- and none ever selects
        # it, because selection compares values.
        rules = copy.deepcopy(shipped[1])
        rules["assets"].append(
            {"selects": "apim.apis[]", "where": {}, "verdict": "gap"})
        assert "schema" in codes(compile_with(rules=rules))

    def test_a_structural_rule_without_a_verdict_is_rejected(self, compile_with, shipped):
        # `_structural` consults the rule for its verdict now, rather than
        # hardcoding one per branch, so the exemption these had is gone.
        rules = copy.deepcopy(shipped[1])
        rules["structural"] = [
            {k: v for k, v in r.items() if k != "verdict"} if r["selects"] == plan_mod.STRUCTURAL_TELEMETRY.selects
            else r
            for r in rules["structural"]
        ]
        result = compile_with(rules=rules)
        assert {"schema", "rule-has-verdict"} & codes(result)


class TestTheCatalogCarriesWhatTheCliInsistsOn:
    """The snapshot records which options the CLI marks [Required]. That half of
    it was written and read by nobody, so a release making an option mandatory
    compiled clean and failed at run time instead."""

    def test_an_option_the_cli_requires_must_be_declared(self, compile_with, shipped):
        surface = copy.deepcopy(shipped[2])
        surface["commands"]["mcp create"]["required"].append("failure-mode")
        result = compile_with(surface=surface)
        assert "cli-required-option-declared" in codes(result)
        assert any("--failure-mode" in str(d) for d in result.errors)

    def test_identity_arguments_are_not_held_against_the_catalog(self, compile_with, shipped):
        # `apply` supplies --gateway-name and friends from the plan's target, so
        # the catalog has no reason to carry them and the shipped one does not.
        surface = copy.deepcopy(shipped[2])
        surface["commands"]["mcp create"]["required"] = sorted(
            {*surface["commands"]["mcp create"]["required"], "gateway-name", "name"}
        )
        assert "cli-required-option-declared" not in codes(compile_with(surface=surface))


class TestEveryRuleFieldHasAReader:
    """A field nothing reads is the same defect as an unreadable match key --
    something written expecting an effect it does not have."""

    def test_a_field_no_site_reads_is_reported(self, compile_with, shipped):
        rules = copy.deepcopy(shipped[1])
        rules["structural"] = [
            {**r, "prerequisiteWhen": ["flatten"]}
            if r["selects"] == plan_mod.STRUCTURAL_WORKSPACE.selects else r
            for r in rules["structural"]
        ]
        result = compile_with(rules=rules)
        unread = [d for d in result.warnings if d.check == "rule-field-unread"]
        assert any("prerequisiteWhen" in str(d) for d in unread), result.warnings

    def test_the_same_field_is_fine_where_a_site_does_read_it(self, compile_with, shipped):
        # The telemetry branch reads prerequisiteWhen; the workspace one does not.
        # Which is the point of asking the site rather than keeping a list here.
        assert not [d for d in compile_with().warnings if d.check == "rule-field-unread"]

    def test_match_and_note_are_never_reported(self, compile_with, shipped):
        rules = copy.deepcopy(shipped[1])
        rules["assets"][0] = {**rules["assets"][0], "note": "for a human reader"}
        assert not [d for d in compile_with(rules=rules).warnings
                    if d.check == "rule-field-unread"]

    def test_an_unreachable_rule_is_not_also_reported_field_by_field(
        self, compile_with, shipped
    ):
        """Nothing can select it, so every field is unread by construction.
        Saying so once per field buries the reachability error underneath.

        `policyFragments` used to be the example here, which is the whole of
        what was wrong with it: the tool collected fragments and the one rule
        describing them was the suite's stock illustration of a rule nothing
        asks for. It is selectable now, so the illustration needs a subject
        that genuinely is not.

        The code is `rule-reachable` rather than `match-value-known` because a
        rule now names its subject outright. Unreachability used to be inferred
        from a value no site compares against; it is now read off the rule.
        """
        rules = copy.deepcopy(shipped[1])
        rules["structural"].append({
            "selects": "apim.loggers[]", "verdict": "handled",
            "answer": "choose", "rationale": "x", "proposal": "accept",
        })
        result = compile_with(rules=rules)
        [reachability] = [d for d in result.errors
                          if d.check == "rule-reachable" and "loggers" in d.message]
        assert "no selection site decides about" in reachability.message
        assert not [d for d in result.warnings
                    if d.check == "rule-field-unread" and "loggers" in str(d)]

    def test_the_shipped_rules_leave_nothing_unread(self, compile_with):
        """--strict has to be a mode that can actually pass on this repo's data."""
        assert compile_with().ok(strict=True), [
            str(d) for d in compile_with().diagnostics
        ]


class TestWhereTakesThreeFormsAndNoMore:
    """`derived` dissolved into `where` because all five of its keys were tests
    on a real field. That is only an improvement while `where` stays small, so
    the forms are closed: equals, one of, present."""

    def test_an_operator_outside_the_three_is_rejected(self, compile_with, shipped):
        rules = copy.deepcopy(shipped[1])
        rule = next(r for r in rules["assets"] if (r.get("where") or {}).get("pattern"))
        rule["where"]["pattern"] = {"matches": "^pass"}
        result = compile_with(rules=rules)
        assert "where-operator" in codes(result)
        [diagnostic] = [d for d in result.errors if d.check == "where-operator"]
        assert "belongs in code" in diagnostic.message

    def test_a_presence_test_with_a_second_key_is_rejected(self, compile_with, shipped):
        # `{"nonEmpty": true, "equals": "x"}` would read as both and be neither.
        rules = copy.deepcopy(shipped[1])
        rule = next(r for r in rules["structural"]
                    if (r.get("where") or {}).get("userAssignedIdentities")
                    == {"nonEmpty": True})
        rule["where"]["userAssignedIdentities"] = {"nonEmpty": True, "equals": "x"}
        assert "where-operator" in codes(compile_with(rules=rules))

    def test_the_shipped_rules_use_only_the_three(self, compile_with):
        assert "where-operator" not in codes(compile_with())


class TestTheCatalogKeepsUpWithTheCli:
    def test_a_newer_release_than_the_catalog_is_reported(self, compile_with, shipped):
        newer = one_newer(shipped[0]["cliEvidence"]["documentedVersion"])
        result = compile_with(newest_release=f"cli-v{newer}")
        assert any(f"{newer} has been released" in str(d) for d in result.suggestions)

    def test_a_newer_release_does_not_fail_the_build(self, compile_with, shipped):
        """A gateway release is not this tool's build to redden. The catalog is
        a claim about one release and stays true when a newer one ships, so
        falling behind is reported and adopted deliberately -- not under the
        duress of every change being blocked until somebody does it."""
        result = compile_with(newest_release="cli-v1.0.0b32")
        assert result.ok(), [str(d) for d in result.errors]

    def test_not_even_strict_fails_on_somebody_elses_release(self, compile_with, shipped):
        """--strict promotes warnings, and this is not one. The catalog is
        right about the release it documents; another one existing is a thing
        to consider, not a defect, and nobody should have to adopt a release
        to get a green build."""
        newer = one_newer(shipped[0]["cliEvidence"]["documentedVersion"])
        result = compile_with(newest_release=f"cli-v{newer}")
        assert result.ok(strict=True), [str(d) for d in result.diagnostics]

    def test_the_release_it_documents_is_not_a_complaint(self, compile_with, shipped):
        documented = shipped[0]["cliEvidence"]["documentedVersion"]
        assert "release-pin" not in codes(compile_with(newest_release=documented))

    def test_an_older_tag_is_not_a_complaint(self, compile_with):
        assert "release-pin" not in codes(compile_with(newest_release="cli-v1.0.0b6"))

    def test_an_unparseable_version_warns_rather_than_passing_quietly(self, compile_with):
        result = compile_with(newest_release="cli-vnightly")
        assert "release-pin" not in codes(result)
        assert any(d.check == "release-pin" for d in result.warnings)

    def test_nothing_to_compare_against_is_silent(self, compile_with):
        """No tags at all is a shallow clone, not a stale catalog."""
        assert compile_with(newest_release="   ").ok()

    def test_it_picks_the_newest_out_of_every_tag(self, compile_with):
        """CI hands it the whole tag list rather than git's idea of the newest,
        so `1.0.0b100` has to beat `1.0.0b99` here and not in `git --sort`."""
        tags = "cli-v1.0.0b6 cli-v1.0.0b99 cli-v1.0.0b31 cli-v1.0.0b100"
        result = compile_with(newest_release=tags)
        assert any("1.0.0b100 has been released" in str(d) for d in result.suggestions)

    def test_an_unreadable_tag_among_readable_ones_is_ignored(self, compile_with, shipped):
        documented = shipped[0]["cliEvidence"]["documentedVersion"]
        result = compile_with(newest_release=f"cli-vnightly cli-v{documented}")
        assert result.ok(strict=True), [str(d) for d in result.diagnostics]

    def test_pinning_an_unpublished_release_is_said_out_loud(self, compile_with):
        """Legitimate while a candidate is being prepared. Worth saying anyway:
        until the tag exists there is no wheel to check the snapshot against,
        so the claim the whole arrangement rests on is unverifiable."""
        result = compile_with(newest_release="cli-v1.0.0b6 cli-v1.0.0b30")
        assert result.ok()
        assert any("newest published release" in str(d) for d in result.warnings)

    @pytest.mark.parametrize("newer,older", [
        ("1.0.0b32", "1.0.0b31"), ("1.0.0b100", "1.0.0b99"),
        ("1.1.0b1", "1.0.0b99"), ("2.0.0b1", "1.9.9b9"),
    ])
    def test_releases_order_by_version_not_by_string(self, newer, older):
        # "1.0.0b100" < "1.0.0b99" as strings, which is how a lexical compare
        # would quietly stop reporting anything after the ninety-ninth release.
        assert compile.release_order(newer) > compile.release_order(older)


class TestTheRegistryDescribesThePlanner:
    """If the registry were a second declaration it would drift; it is not."""

    def test_every_section_has_at_least_one_site(self):
        sections = {selector.section for selector in dispatch.REGISTRY}
        assert sections == {"assets", "structural", "policies"}

    def test_each_structural_branch_declares_its_own_reads(self):
        """One selector for all six branches would have to declare the union of
        what they read, which excuses a field on one rule because another branch
        happens to read it."""
        structural = [s for s in dispatch.REGISTRY if s.section == "structural"]
        assert len(structural) > 1
        telemetry = next(s for s in structural if "telemetry" in s.site)
        workspace = next(s for s in structural if "workspace" in s.site)
        assert "prerequisiteWhen" in telemetry.reads
        assert "prerequisiteWhen" not in workspace.reads

    def test_a_selector_can_go_in_a_set(self):
        # A frozen dataclass holding a Mapping generates a __hash__ that raises.
        assert len(set(dispatch.REGISTRY)) == len(dispatch.REGISTRY)

    def test_a_selector_rejects_a_rule_pinning_a_key_it_ignores(self):
        site = next(s for s in dispatch.REGISTRY if s.site == "plan._agent")
        assert site.governs({"selects": "apim.apis[]", "where": {"type": "a2a"}})
        # An extra key would be silently ignored at selection time, so the rule
        # would match more broadly than it reads.
        assert not site.governs(
            {"selects": "apim.apis[]", "where": {"pattern": "passthrough"}})

    def test_a_selector_rejects_a_value_it_never_compares_against(self):
        site = next(s for s in dispatch.REGISTRY if s.site == "plan._agent")
        assert not site.governs({"selects": "apim.backends[]"})


class TestTheKnownPolicyVocabularyIsAnswered:
    """The terminal rule is a net, and a net makes a poor mapping.

    Ten elements matched no rule at all and were dropped where they were
    classified, three of them carrying backend credentials. A terminal rule
    stops the dropping, but it would just as happily answer for an element
    somebody never got round to -- so what it may answer for is held down here.
    """

    def _trimmed_of_fallback(self, rules):
        trimmed = copy.deepcopy(rules)
        trimmed["policies"] = [r for r in trimmed["policies"] if not r.get("fallback")]
        return trimmed

    def _without(self, rules, **match):
        trimmed = copy.deepcopy(rules)
        trimmed["policies"] = [
            rule for rule in trimmed["policies"]
            if not all((rule.get("where") or {}).get(k) == v for k, v in match.items())
        ]
        return trimmed

    def test_an_element_left_to_the_terminal_rule_is_an_error(self, compile_with, shipped):
        _, rules, _ = shipped
        result = compile_with(rules=self._without(
            rules, name=["authentication-basic", "authentication-certificate",
                         "get-authorization-context"]))
        assert "policy-vocabulary" in codes(result)
        [diagnostic] = [d for d in result.errors if d.check == "policy-vocabulary"]
        # Named, because "something is unmapped" is not a fix.
        assert "authentication-basic" in diagnostic.message
        assert "backendAuthentication" in diagnostic.message

    def test_the_shipped_rules_leave_nothing_to_it(self, compile_with):
        assert "policy-vocabulary" not in codes(compile_with())

    def test_losing_the_terminal_rule_is_an_error_of_its_own(self, compile_with, shipped):
        # Without it an unknown element resolves to nothing, and resolving to
        # nothing is what the planner used to drop in silence.
        _, rules, _ = shipped
        result = compile_with(rules=self._trimmed_of_fallback(rules))
        assert "policy-terminal" in codes(result)

    def test_a_second_terminal_rule_is_no_longer_a_tie(self, compile_with, shipped):
        """Two fallbacks is the shipped arrangement, not a mistake.

        The expression rule and the terminal rule are both fallbacks: each
        answers a subject no ordinary rule matched, and when both do they
        combine like any other pair. Selection was first-match when a second
        one meant one was never reached.
        """
        _, rules, _ = shipped
        doubled = copy.deepcopy(rules)
        terminal = next(r for r in doubled["policies"]
                        if r.get("fallback") and not (r.get("where") or {}))
        doubled["policies"].append({**copy.deepcopy(terminal), "id": "policies/terminal-2"})
        result = compile_with(rules=doubled)
        assert "rule-unique" not in codes(result)
        assert "policy-terminal" not in codes(result)


class TestEveryPartialWhenConditionDoesSomething:
    """The vocabulary with two declarations and no join between them.

    `$defs.partialWhen` in rules.schema.json said which condition names were
    legal; `plan._PARTIAL_WHEN` says which ones do anything. Closing the schema
    to a named set answered one direction only. The other -- adding a condition
    to the schema and to a rule and forgetting the predicate -- passed every
    gate and left the rule inert, so the element kept the stronger verdict while
    the rule existed to say the mapping was lossy.

    No test could have caught it. *Renaming* the one condition that existed
    fails two tests in `test_plan.py`, because they pin its behaviour;
    *adding* one that is never implemented has no behaviour to pin, and adding
    conditions is how this vocabulary grows.
    """

    def _widened(self, name="inUnconditionalSection"):
        """The schema with a condition nothing implements made legal."""
        schema = copy.deepcopy(compile._rules_schema())
        schema["$defs"]["partialWhen"]["properties"][name] = {
            "const": True, "description": "A condition the planner never learned.",
        }
        return schema

    def _demoting_on(self, rules, name):
        """The issue's repro: a native rule given a condition and an overlay."""
        edited = copy.deepcopy(rules)
        rule = next(r for r in edited["policies"] if r.get("id") == "policies/ip-filter")
        rule["partialWhen"] = {name: True}
        rule["partial"] = {
            "answer": "choose",
            "options": ["accept", "retain-in-apim"],
            "proposal": "retain-in-apim",
            "rationale": "Expression-driven filter.",
        }
        return edited

    def test_a_rule_demoting_on_a_condition_nothing_implements_is_caught(self, shipped):
        """The whole repro, schema and rule together, planner untouched."""
        _, rules, _ = shipped
        out = compile.Compilation()
        compile.check_partial_when_conditions(
            self._demoting_on(rules, "inUnconditionalSection"), self._widened(), out)
        messages = [d.message for d in out.errors if d.check == "partial-when-implemented"]
        # Both halves named: the rule that would never fire, and the schema key
        # that let it be written. Either alone leaves the reader guessing.
        assert any("ip-filter" in m and "inUnconditionalSection" in m for m in messages)
        assert any("rules.schema.json allows" in m for m in messages)

    def test_the_rule_alone_is_enough_to_fail_the_shipped_compile(self, compile_with, shipped):
        """Through `compile_contract`, the way CI runs it."""
        _, rules, _ = shipped
        result = compile_with(rules=self._demoting_on(rules, "inUnconditionalSection"))
        assert "partial-when-implemented" in codes(result)

    def test_widening_the_schema_alone_is_caught_before_any_rule_uses_it(self, shipped):
        """Cheaper here than one rule later, and the edit that does it is this one."""
        _, rules, _ = shipped
        out = compile.Compilation()
        compile.check_partial_when_conditions(rules, self._widened(), out)
        [diagnostic] = [d for d in out.errors if d.check == "partial-when-implemented"]
        assert "inUnconditionalSection" in diagnostic.message

    def test_a_condition_the_schema_forbids_is_caught_too(self, shipped):
        """The opposite mistake: a condition that works, rejected for its shape."""
        _, rules, _ = shipped
        narrowed = copy.deepcopy(compile._rules_schema())
        narrowed["$defs"]["partialWhen"]["properties"].pop("hasExpression")
        out = compile.Compilation()
        compile.check_partial_when_conditions(rules, narrowed, out)
        [diagnostic] = [d for d in out.errors if d.check == "partial-when-declared"]
        assert "hasExpression" in diagnostic.message

    def test_the_shipped_schema_and_planner_name_the_same_set(self):
        declared = set(compile._rules_schema()["$defs"]["partialWhen"]["properties"])
        assert declared == set(plan_mod.PARTIAL_WHEN_CONDITIONS)

    def test_the_shipped_rules_demote_on_nothing_inert(self, compile_with):
        assert "partial-when-implemented" not in codes(compile_with())
        assert "partial-when-declared" not in codes(compile_with())

    def test_the_declaration_is_the_predicates_and_not_a_list_beside_them(self):
        """A list written out separately is the second declaration again."""
        assert plan_mod.PARTIAL_WHEN_CONDITIONS == tuple(plan_mod._PARTIAL_WHEN)


class TestACleanRunSaysWhatItChecked:
    """A compile that only speaks up on failure leaves the reader of a green
    run unable to tell thorough from vacuous -- and this contract shipped a
    command that existed in no release, through a green suite."""

    def test_every_check_reports_what_it_covered(self, compile_with, shipped):
        documented = shipped[0]["cliEvidence"]["documentedVersion"]
        covered = compile_with(newest_release=f"cli-v{documented}").covered
        assert len(covered) == 15, covered

    def test_the_counts_are_the_real_ones(self, compile_with, shipped):
        catalog, rules, surface = shipped
        covered = " ".join(compile_with().covered)
        assert f"{len(catalog['capabilities'])} capabilities" in covered
        assert f"{len(surface['commands'])} commands" in covered

    def test_without_tags_the_release_line_is_absent(self, compile_with):
        """Nothing was compared, so claiming a check ran would be a lie."""
        covered = " ".join(compile_with().covered)
        assert "published release" not in covered


class TestTheDecisionsStayInTheFile:
    """Twelve decisions were written in `plan.py` while `ARCHITECTURE.md`
    described them as data. These are what stops that reopening quietly."""

    def test_a_site_with_no_rule_is_an_error(self, compile_with, shipped):
        _, rules, _ = shipped
        stripped = copy.deepcopy(rules)
        stripped["assets"] = [r for r in stripped["assets"]
                              if r.get("selects") != plan_mod.SESSION_AFFINITY_RULE.selects]
        result = compile_with(rules=stripped)
        assert "subject-has-rule" in codes(result)
        [diagnostic] = [d for d in result.errors if d.check == "subject-has-rule"]
        # Named, with where the question is asked, because "something is
        # unanswered" is not a fix.
        assert "sessionAffinity" in diagnostic.message
        assert "plan._pool_affinity" in diagnostic.message

    def test_the_shipped_rules_answer_every_site(self, compile_with):
        assert "subject-has-rule" not in codes(compile_with())

    def test_a_where_key_reading_no_real_field_is_an_error(self):
        """The failure `rule-reachable` cannot see: the key is one a site reads,
        so the rule looks selectable and simply never fires."""
        from migrate_apim import compile as compile_mod
        from migrate_apim.dispatch import Selector

        bogus = Selector(
            section="assets", selects="assets.models[].endpoints.surface",
            keys=("nope",), values={}, site="test",
        )
        out = compile_mod.Compilation()
        with _only_site(bogus):
            compile_mod.check_paths_are_fields({}, compile_mod._inventory_schema(), out)
        [diagnostic] = [d for d in out.errors if d.check == "inventory-path"]
        assert "surface.nope" in diagnostic.message

    def test_a_path_no_record_lives_at_is_an_error(self):
        """The half that used to go unchecked: a site could name its subject
        anything, because the subject was a label rather than a place."""
        from migrate_apim import compile as compile_mod
        from migrate_apim.dispatch import Selector

        bogus = Selector(
            section="assets", selects="assets.modelApis[].surface", keys=(), values={},
            site="test",
        )
        out = compile_mod.Compilation()
        with _only_site(bogus):
            compile_mod.check_paths_are_fields({}, compile_mod._inventory_schema(), out)
        [diagnostic] = [d for d in out.errors if d.check == "inventory-path"]
        assert "assets.modelApis[].surface" in diagnostic.message

    def test_a_computed_key_is_not_held_to_a_field(self):
        """A fragment's disposition is what this migration makes of it, so no
        document carries it. Said by the site rather than skipped silently."""
        from migrate_apim import compile as compile_mod

        site = next(s for s in dispatch.REGISTRY if s.site == "plan._policy_fragments")
        assert site.computed == ("disposition",)
        out = compile_mod.Compilation()
        with _only_site(site):
            compile_mod.check_paths_are_fields({}, compile_mod._inventory_schema(), out)
        assert not out.errors

    def test_the_shipped_paths_all_exist(self, compile_with):
        assert "inventory-path" not in codes(compile_with())


@contextlib.contextmanager
def _only_site(site):
    """Run a registry-wide check against one selector, without mutating the rest."""
    from migrate_apim import dispatch

    saved = list(dispatch.REGISTRY)
    dispatch.REGISTRY[:] = [site]
    try:
        yield
    finally:
        dispatch.REGISTRY[:] = saved


class TestAnApimPathIsApimAllTheWayDown:
    """The defect that got past `check_paths_are_fields`, and why it did.

    `apim.apis[].endpoints.surface` compiled clean. Both halves were declared in
    inventory.schema.json, so the path check was satisfied -- but the schema is
    a file we write, and widening it by hand is what made it certify a path APIM
    has nothing to do with. `endpoints` is this tool's decomposition and
    `surface` is a judgment about the *target*, measured against AI Gateway's
    four publishable routes.

    So this check asks the collector rather than the schema: the fields come
    from `_api_source`, the one place an APIM API's fields are written down.

    The rule is narrower than "no derived data on an APIM object", which would
    be too strict to be useful. `apim.apis[]` narrowed on `pattern` is honest --
    an APIM object, this tool's reading of it, and a reader can tell which is
    which. What a reading may not be is a path *segment*, because the path is
    the claim about whose object it is.
    """

    def _errors(self, selects, keys=()):
        saved = list(dispatch.REGISTRY)
        dispatch.REGISTRY.clear()
        dispatch.REGISTRY.append(dispatch.Selector(
            section="assets", selects=selects, keys=keys, values={}, site="test.site"))
        try:
            out = compile.Compilation()
            compile.check_apim_paths_are_apim(out)
            return {d.check for d in out.errors}
        finally:
            dispatch.REGISTRY.clear()
            dispatch.REGISTRY.extend(saved)

    def test_a_decomposition_of_ours_in_the_path_is_caught(self):
        """The exact path that shipped before this check existed."""
        assert "apim-path-is-apim" in self._errors("apim.apis[].endpoints.surface")

    def test_another_invented_block_is_caught_too(self):
        # Not by name: by asking what APIM returns, so one nobody thought of is
        # caught the same way as one that already happened.
        assert "apim-path-is-apim" in self._errors("apim.apis[].models")

    def test_a_reading_used_as_a_path_segment_is_caught(self):
        assert "apim-path-is-apim" in self._errors("apim.apis[].pattern")

    def test_a_reading_of_a_different_object_is_caught(self):
        # `group` reads an operation's urlTemplate; an API does not have one.
        assert "apim-path-is-apim" in self._errors("apim.apis[]", ("group",))

    def test_a_reading_as_a_where_key_is_fine(self):
        assert not self._errors("apim.apis[]", ("type", "pattern", "role"))
        assert not self._errors("apim.apis[].operations[]", ("group", "publishable"))

    def test_the_service_is_held_to_the_same_standard(self):
        """`service.*` escaped this check for a while, only because its paths do
        not begin with `apim.`.

        That is how `service.networking.targetRequirement` survived a pass that
        caught `apim.apis[].endpoints.surface`: the same defect, a synthesised
        block and a judgment about the gateway, under a root that happened to be
        spelled differently. The service is APIM's resource, so its paths answer
        to the same rule.
        """
        assert "apim-path-is-apim" in self._errors("service.networking.targetRequirement")
        assert "apim-path-is-apim" in self._errors("service.networking")

    def test_the_service_itself_and_its_arm_blocks_are_fine(self):
        assert not self._errors("service", ("needsSubnet",))
        assert not self._errors("service.identity", ("userAssignedIdentities",))

    def test_the_shipped_sites_all_hold(self, compile_with):
        assert [d for d in compile_with().errors] == []


class TestASiteDoesNotClaimAnotherSitesRule:
    """`governs` is a subset test, so a site reading more keys claims rules
    about something else unless it says which literals it compares against.

    `plan._mcp` reads `(type, pattern)`; the agent rule pins only `type`. With
    no vocabulary for `type`, the MCP site governed it. Nothing failed at
    runtime -- the criteria still picked the right rule -- but `rule-field-unread`
    then asked a site that never builds the item what it reads, which is the
    question that check exists to ask correctly.
    """

    def test_the_shipped_rules_each_have_one_site(self, compile_with):
        assert "rule-one-site" not in codes(compile_with())

    def test_a_site_claiming_another_rule_is_caught(self, shipped):
        saved = list(dispatch.REGISTRY)
        dispatch.REGISTRY.clear()
        try:
            # Two sites on one path, the wider one with no vocabulary to tell
            # them apart. This is the shape the MCP site had.
            dispatch.REGISTRY.extend([
                dispatch.Selector(section="assets", selects="apim.apis[]",
                                  keys=("type", "pattern"), values={}, site="wide"),
                dispatch.Selector(section="assets", selects="apim.apis[]",
                                  keys=("type",), values={"type": ("a2a",)}, site="narrow"),
            ])
            out = compile.Compilation()
            compile.check_each_rule_has_one_site(
                {"assets": [{"selects": "apim.apis[]", "where": {"type": "a2a"}}]}, out)
            assert {d.check for d in out.errors} == {"rule-one-site"}
        finally:
            dispatch.REGISTRY.clear()
            dispatch.REGISTRY.extend(saved)

    def test_a_vocabulary_on_the_wider_site_resolves_it(self):
        saved = list(dispatch.REGISTRY)
        dispatch.REGISTRY.clear()
        try:
            dispatch.REGISTRY.extend([
                dispatch.Selector(section="assets", selects="apim.apis[]",
                                  keys=("type", "pattern"), values={"type": ("mcp",)}, site="wide"),
                dispatch.Selector(section="assets", selects="apim.apis[]",
                                  keys=("type",), values={"type": ("a2a",)}, site="narrow"),
            ])
            out = compile.Compilation()
            compile.check_each_rule_has_one_site(
                {"assets": [{"selects": "apim.apis[]", "where": {"type": "a2a"}}]}, out)
            assert not out.errors
        finally:
            dispatch.REGISTRY.clear()
            dispatch.REGISTRY.extend(saved)


class TestASiteSaysWhichLiteralsItCompares:
    """The surface question moved onto operations and its vocabulary did not
    follow: `keys` became `("group",)` while `values` still named `status`, so
    the stale entry constrained nothing and any `group` literal passed."""

    def test_the_surface_sites_pin_their_literals(self):
        for site_name, key, literal in (("plan._model surface", "group", "wildcard"),
                                        ("plan._model surface partial", "publishable", False)):
            site = next(s for s in dispatch.REGISTRY if s.site == site_name)
            assert key in site.values, f"{site_name} does not say what {key!r} may be"
            assert literal in site.values[key]

    def test_every_sites_vocabulary_names_a_key_it_reads(self):
        """A `values` entry for a key the site does not read constrains nothing.

        That is how the stale `status` entry survived the move: it looked like a
        vocabulary and was dead weight.
        """
        stale = [(s.site, key) for s in dispatch.REGISTRY
                 for key in s.values if key not in s.keys]
        assert not stale, stale
