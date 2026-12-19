"""What several rules say about one subject together.

Selection used to be first-match, so a rule's correctness depended on which
other rules existed and which pass they sat in. Every applicable rule applies
now, and this is where what they add up to is decided -- so it is checked here
directly, not only through the rules that happen to ship.
"""

from __future__ import annotations

import pytest

from migrate_apim import dispatch


def rule(**fields):
    return {"selects": "apim.policies[].elements[]", **fields}


class TestTheVerdictSeveralRulesReach:
    """`notApplicable` is dropped, one survivor wins, disagreement is partial."""

    @pytest.mark.parametrize("verdicts, expected", [
        ([], "notApplicable"),
        (["notApplicable"], "notApplicable"),
        (["notApplicable", "notApplicable"], "notApplicable"),
        (["native"], "native"),
        (["gap"], "gap"),
        (["partial"], "partial"),
        (["native", "native"], "native"),
        (["gap", "gap"], "gap"),
        # Plumbing claims nothing, so it cannot outvote a rule that does.
        (["native", "notApplicable"], "native"),
        (["gap", "notApplicable"], "gap"),
        # The whole model: a rule saying it maps and another saying some
        # property of it does not are both true, and together they describe
        # native support with gaps.
        (["native", "gap"], "partial"),
        (["native", "partial"], "partial"),
        (["gap", "partial"], "partial"),
        (["native", "gap", "partial"], "partial"),
    ])
    def test_the_table(self, verdicts, expected):
        assert dispatch.combine_verdicts(verdicts) == expected

    def test_it_does_not_depend_on_order(self):
        """There is no first rule, so there is no order to get wrong."""
        import itertools

        for verdicts in (["native", "gap"], ["partial", "notApplicable", "gap"],
                         ["native", "gap", "notApplicable"]):
            answers = {dispatch.combine_verdicts(order)
                       for order in itertools.permutations(verdicts)}
            assert len(answers) == 1, (verdicts, answers)


class TestOneRuleComesBackAsWritten:
    def test_a_single_rule_is_not_rewritten(self):
        """Every subject matched by exactly one rule must survive this change
        untouched, or the whole golden moves for reasons unrelated to
        combining. Keys and all, including the ones combining does not read."""
        only = rule(verdict="gap", rationale="x", note="n", batchOn=["counter-key"])
        assert dispatch.combine([only]) == only

    def test_no_rules_is_an_empty_decision(self):
        """Sites read `rule.get(...)` with their own defaults, which is what
        they did when selection could miss."""
        assert dispatch.combine([]) == {}


class TestWhatTheRulesOfferTogether:
    def test_options_are_the_union(self):
        """A choice any applicable rule offers is a choice that exists."""
        combined = dispatch.combine([
            rule(verdict="partial", options=["entra-rbac"]),
            rule(verdict="gap", options=["compensate", "retain-in-apim"]),
        ])
        assert [o["value"] if isinstance(o, dict) else o for o in combined["options"]] == [
            "entra-rbac", "compensate", "retain-in-apim"]

    def test_an_option_offered_twice_is_offered_once(self):
        combined = dispatch.combine([
            rule(verdict="gap", options=[{"value": "retain-in-apim", "consequence": "first"}]),
            rule(verdict="gap", options=[{"value": "retain-in-apim", "consequence": "second"}]),
        ])
        assert len(combined["options"]) == 1
        assert combined["options"][0]["consequence"] == "first"

    def test_rationales_say_every_reason(self):
        combined = dispatch.combine([
            rule(verdict="native", rationale="It maps."),
            rule(verdict="gap", rationale="This property does not."),
        ])
        assert combined["rationale"] == "It maps. This property does not."

    def test_supply_subsumes_choose(self):
        """A decision that needs data named is not answered by picking."""
        combined = dispatch.combine([
            rule(verdict="partial", answer="choose", options=["a"]),
            rule(verdict="partial", answer="supply", options=["b"]),
        ])
        assert combined["answer"] == "supply"

    def test_one_rule_insisting_blocks(self):
        combined = dispatch.combine([
            rule(verdict="gap", options=["a"]),
            rule(verdict="gap", options=["b"], blocking=True),
        ])
        assert combined["blocking"] is True


class TestTheProposalIsTheSafestOffered:
    """A decision assembled from several rules should not be bolder than any
    single rule that made it."""

    @pytest.mark.parametrize("proposals, expected", [
        (["accept", "retain-in-apim"], "retain-in-apim"),
        (["retain-in-apim", "accept"], "retain-in-apim"),
        (["compensate", "accept"], "compensate"),
        (["block", "retain-in-apim", "accept"], "block"),
    ])
    def test_the_most_conservative_wins(self, proposals, expected):
        combined = dispatch.combine([
            rule(verdict="gap", proposal=proposal, options=proposals)
            for proposal in proposals
        ])
        assert combined["proposal"] == expected

    def test_only_rules_at_the_governing_verdict_propose(self):
        """A `native` rule asks nothing, so it has no say in the answer. Were
        every contributor counted, a rule that proposes nothing at all could
        still drag the proposal of one that does."""
        combined = dispatch.combine([
            rule(verdict="native", proposal="accept", options=["accept"]),
            rule(verdict="native", proposal="accept", options=["accept"]),
            rule(verdict="gap", proposal="retain-in-apim", options=["retain-in-apim"]),
        ])
        # native + gap is partial, and neither contributor carries that verdict,
        # so every proposal is in play and the safest of them wins.
        assert combined["verdict"] == "partial"
        assert combined["proposal"] == "retain-in-apim"


class TestAMatchIsDrivenByWhatTheRulePins:
    """`holds_all` asks the rule's keys, not the caller's.

    Driven by the criteria instead, a key the rule left out was compared
    against `None` and the rule matched only a subject carrying nothing there.
    That made omission a negative claim, which is how the file emulated
    specificity without saying so.
    """

    def test_a_rule_pinning_nothing_applies_to_anything(self):
        assert dispatch.holds_all({}, {"anything": "at all"}) is True

    def test_a_key_the_rule_omits_does_not_narrow_it(self):
        where = {"catalogueFetched": False}
        assert dispatch.holds_all(where, {"catalogueFetched": False,
                                          "discoverySource": "armDeployments"}) is True

    def test_a_key_the_rule_pins_still_narrows_it(self):
        where = {"catalogueFetched": False, "discoverySource": "modelsEndpoint"}
        assert dispatch.holds_all(where, {"catalogueFetched": False,
                                          "discoverySource": "armDeployments"}) is False
        assert dispatch.holds_all(where, {"catalogueFetched": False,
                                          "discoverySource": "modelsEndpoint"}) is True

    def test_both_catalogue_rules_reach_one_subject(self):
        """The specific rule and the general one, which is the overlap the
        second `discoverySource=None` call used to work around."""
        specific = {"catalogueFetched": False, "discoverySource": "modelsEndpoint"}
        general = {"catalogueFetched": False}
        subject = {"catalogueFetched": False, "discoverySource": "modelsEndpoint"}
        assert dispatch.holds_all(specific, subject)
        assert dispatch.holds_all(general, subject)
