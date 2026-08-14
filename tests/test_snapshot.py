"""Looking back, which no competitor does.

Every cost tool projects a saving. The claim worth making is that the invoice
actually moved — and that needs a record taken before the change, which is why
this exists now rather than when it will first be read.

Most of these tests are about what it refuses to conclude. A finding that has
gone is not proof it was fixed: it also disappears when a permission is
withdrawn or a rule is rewritten, and those are indistinguishable from success
unless you check.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from cloudlens.model import snapshot as snap


@dataclass
class Fake:
    rule_id: str
    resource_id: str
    monthly_saving: float
    title: str = "t"


def _baseline(findings, spend=1000.0, taken="2026-07-14", rules=None):
    return snap.Snapshot(
        taken=taken, account="123", monthly_spend=spend,
        rules_run=rules if rules is not None else [f.rule_id for f in findings],
        findings=[snap.Recorded(f.rule_id, f.resource_id, f.monthly_saving,
                                f.title) for f in findings],
    )


def test_a_finding_that_went_away_is_reported_as_resolved():
    before = _baseline([Fake("idle-elastic-ip", "eip-1", 40.0)])
    change = snap.compare(
        before, [], monthly_spend=960.0, rules_run=["idle-elastic-ip"],
        today="2026-08-14",
    )
    assert [r.resource_id for r in change.resolved] == ["eip-1"]
    assert change.days == 31


def test_a_finding_whose_rule_did_not_run_is_not_called_fixed():
    """A withdrawn permission looks exactly like success from here."""
    before = _baseline([Fake("ecr-untagged", "repo", 12.0)])
    change = snap.compare(
        before, [], monthly_spend=1000.0, rules_run=["idle-elastic-ip"],
        today="2026-08-14",
    )
    assert change.resolved == []
    assert [r.resource_id for r in change.unverifiable] == ["repo"]


def test_the_bill_falling_corroborates_a_resolved_finding():
    before = _baseline([Fake("idle-elastic-ip", "eip-1", 40.0)])
    change = snap.compare(
        before, [], monthly_spend=955.0, rules_run=["idle-elastic-ip"],
        today="2026-08-14",
    )
    assert change.bill_moved_as_predicted


def test_a_bill_that_did_not_move_is_not_dressed_up_as_success():
    """The finding is gone and the money is not. Saying so is the point."""
    before = _baseline([Fake("idle-elastic-ip", "eip-1", 40.0)])
    change = snap.compare(
        before, [], monthly_spend=1000.0, rules_run=["idle-elastic-ip"],
        today="2026-08-14",
    )
    assert change.resolved
    assert not change.bill_moved_as_predicted


def test_a_bill_that_rose_never_corroborates():
    before = _baseline([Fake("idle-elastic-ip", "eip-1", 40.0)])
    change = snap.compare(
        before, [], monthly_spend=1200.0, rules_run=["idle-elastic-ip"],
        today="2026-08-14",
    )
    assert not change.bill_moved_as_predicted


def test_something_that_appeared_since_is_separated_from_what_remains():
    before = _baseline([Fake("idle-elastic-ip", "eip-1", 40.0)])
    change = snap.compare(
        before,
        [Fake("idle-elastic-ip", "eip-1", 40.0), Fake("gp2-to-gp3", "vol-9", 5.0)],
        monthly_spend=1000.0, rules_run=["idle-elastic-ip", "gp2-to-gp3"],
        today="2026-08-14",
    )
    assert [r.resource_id for r in change.appeared] == ["vol-9"]
    assert [r.resource_id for r in change.remaining] == ["eip-1"]
    assert change.resolved == []


def test_a_snapshot_survives_a_round_trip(tmp_path):
    before = _baseline([Fake("idle-elastic-ip", "eip-1", 40.0)])
    snap.write(before, directory=tmp_path)
    again = snap.read("123", directory=tmp_path)

    assert again.taken == before.taken
    assert again.avoidable == pytest.approx(40.0)
    assert again.rules_run == ["idle-elastic-ip"]


def test_a_missing_or_corrupt_baseline_is_simply_absent(tmp_path):
    assert snap.read("nope", directory=tmp_path) is None
    (tmp_path / "123.json").write_text("{not json")
    assert snap.read("123", directory=tmp_path) is None


def test_only_priced_findings_are_recorded():
    """Headlines claim no saving, so they cannot be resolved or regressed."""
    taken = snap.capture(
        [Fake("account-appears-dormant", "", 0.0), Fake("gp2-to-gp3", "v", 5.0)],
        account="123", monthly_spend=100.0, rules_run=["gp2-to-gp3"],
    )
    assert [f.rule_id for f in taken.findings] == ["gp2-to-gp3"]
