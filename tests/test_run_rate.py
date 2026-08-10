"""Charges that started recently, priced at what they cost from here on.

A saving is a forward-looking number: what stops being spent if you act. For a
charge that has been running all along, the historical average answers that.
For one that just started, it does not.

A real EKS cluster crossed out of standard support twelve days before a run.
AWS had billed $108 of penalty in nine days — about $365/month at that rate —
and averaging it across the three billing periods on the bill reported $55.
Understating is a smaller sin than overstating and still wrong: it is the
difference between a finding somebody acts on this week and one they file.
"""

from __future__ import annotations

import pytest

from cloudlens.analyze import engine
from cloudlens.store import Store


@pytest.fixture
def store():
    """civicguard's real shape: the penalty begins near the end of the bill."""
    with Store() as s:
        s.sql("""
            CREATE TABLE cur_lines AS SELECT * FROM (VALUES
                ('Amazon EKS','USE1-AmazonEKS-Hours:extendedSupport','c','us-east-1',
                 216.0, 108.00, '2026-08', DATE '2026-08-01'),
                ('Amazon EKS','USE1-AmazonEKS-Hours:extendedSupport','c','us-east-1',
                 72.0, 36.00, '2026-07', DATE '2026-07-30'),
                ('Amazon EKS','USE1-AmazonEKS-Hours:perCluster','c','us-east-1',
                 730.0, 73.00, '2026-06', DATE '2026-06-01')
            ) AS t(product_code, usage_type, resource_id, region,
                   usage_amount, net_amortized_cost, billing_period, usage_start)
        """)
        # Nine distinct days of penalty in the latest period, as on the real bill.
        for day in range(2, 10):
            s.sql(
                "INSERT INTO cur_lines VALUES ('Amazon EKS',"
                "'USE1-AmazonEKS-Hours:extendedSupport','c','us-east-1',"
                f"0.0, 0.0, '2026-08', DATE '2026-08-0{day}')"
            )
        yield s


def _eks(store):
    return [f for f in engine.run(store, months=3)
            if f.rule_id == "eks-extended-support"]


def test_the_penalty_is_priced_at_what_it_now_costs_a_month(store):
    """$108 over 9 days is $12/day, which is $364.80 a month."""
    found = _eks(store)
    assert found
    assert float(found[0].monthly_saving) == pytest.approx(364.80, abs=1.0)


def test_averaging_over_the_whole_bill_would_have_understated_it(store):
    """The bug this replaces: $144 / 3 periods = $48, for a $365 charge."""
    found = _eks(store)
    naive = (108.00 + 36.00) / 3
    assert float(found[0].monthly_saving) > naive * 5


def test_the_evidence_says_it_keeps_running(store):
    """A charge that grows until someone acts should read as one."""
    found = _eks(store)
    assert "does not stop until" in " ".join(found[0].evidence)


def test_a_finding_never_divides_by_more_periods_than_it_appeared_in(store):
    """The general form of the same error, now handled in the engine."""
    found = _eks(store)
    # Priced from the latest period alone, so three periods of bill history
    # cannot shrink it.
    assert float(found[0].monthly_saving) > 100
