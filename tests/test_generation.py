"""Superseded hardware, orphaned snapshots, and not counting both at once.

Two gaps OptScale covers and this did not, both real on a test account: 4
snapshots holding 200 GB against volumes that no longer exist, and instances
still on t2 where t3 is cheaper and faster.

Adding them exposed a double count that had nothing to do with either rule.
"""

from __future__ import annotations

import pytest

from cloudlens.analyze import generation
from cloudlens.analyze.generation import OldGeneration, OrphanSnapshot
from cloudlens.analyze.findings import Confidence, Finding, Risk, WasteClass
from cloudlens.store import Store


@pytest.fixture
def store():
    with Store() as s:
        s.sql("""
            CREATE TABLE cur_lines AS SELECT * FROM (VALUES
                ('Amazon EC2','USE2-EBS:SnapshotUsage','us-east-2', 227.0, 11.37),
                ('Amazon EC2','USE2-BoxUsage:t2.large','us-east-2', 730.0, 77.62)
            ) AS t(product_code, usage_type, region, usage_amount,
                   net_amortized_cost)
        """)
        yield s


def test_only_the_orphaned_share_of_snapshot_storage_is_claimed(store):
    """200 of 227 billed GB are orphaned, so 88% of the line — not all of it."""
    found = generation.analyse(
        store,
        [OrphanSnapshot(region="us-east-2", gigabytes=200, count=4,
                        oldest_days=400)],
        [], months=1,
    )
    assert len(found) == 1
    assert float(found[0].monthly_saving) == pytest.approx(11.37 * 200 / 227, abs=0.1)


def test_deleting_a_snapshot_is_flagged_as_unrecoverable(store):
    """It may be the only copy of a volume somebody deleted on purpose."""
    found = generation.analyse(
        store,
        [OrphanSnapshot(region="us-east-2", gigabytes=200, count=4,
                        oldest_days=400)],
        [], months=1,
    )
    assert "There is none" in found[0].rollback
    assert "meant to keep" in found[0].failure_statement


def test_a_superseded_family_is_named_with_its_replacement(store):
    found = generation.analyse(
        store, [],
        [OldGeneration(instance="i-1", name="web", instance_type="t2.large",
                       replacement="t3.large", region="us-east-2")],
        months=1,
    )
    assert float(found[0].monthly_saving) == pytest.approx(77.62 * 0.10, abs=0.01)
    assert "unlimited mode" in found[0].failure_statement


def test_current_generation_instances_are_not_flagged():
    assert "t3" not in generation.SUPERSEDED
    assert generation.SUPERSEDED["t2"] == "t3"
    assert generation.SUPERSEDED["m4"] == "m5"


def _reduction(rule_id, resource, saving):
    return Finding(
        id=f"{rule_id}-1", rule_id=rule_id, title=rule_id,
        waste_class=WasteClass.PRICE, monthly_saving=saving,
        confidence=Confidence.DERIVED, risk=Risk.LOW,
        evidence=["x"], fix="x", blast_radius="x", rollback="x",
        failure_statement="x", resource_id=resource,
    )


def test_two_reductions_on_one_instance_do_not_add(store):
    """A t2.large peaking at 4% is both oversized and a generation behind.

    50% and 10% of the same instance is not 60%: the second applies to what
    the first leaves. Reported together it claims a saving the machine cannot
    deliver.
    """
    from cloudlens.analyze import dedupe

    kept, dropped = dedupe.apply(store, [
        _reduction("instance-larger-than-its-work", "i-1", 38.80),
        _reduction("superseded-instance-generation", "i-1", 7.76),
    ], months=1)

    assert len(kept) == 1
    assert float(kept[0].monthly_saving) == pytest.approx(38.80)
    assert dropped and "do not add" in dropped[0].reason


def test_reductions_on_different_instances_both_survive(store):
    from cloudlens.analyze import dedupe

    kept, _ = dedupe.apply(store, [
        _reduction("instance-larger-than-its-work", "i-1", 38.80),
        _reduction("superseded-instance-generation", "i-2", 0.97),
    ], months=1)
    assert len(kept) == 2
