"""Pricing an idle resource the bill does not name.

Without a billing export the bill carries no resource ids, so a correctly
detected idle RDS instance was demoted to an unpriced footnote. Finding
something and being unable to say what it costs reads, to whoever gets the
report, exactly like not finding it.

The competing report priced that same instance at $61.32/month by assuming a
full month at list price. That figure was larger than the account's entire RDS
bill in two of the three months it covered. The honest number is $6.79: the
instances ran about 81 hours a month, and two of them share the one line on
the bill.
"""

from __future__ import annotations

import pytest

from cloudlens.model.shape import HOURS_PER_MONTH, Shape, price
from cloudlens.store import Store

MULTI_AZ_SMALL = Shape(
    resource="iqi-prod-db",
    service="Amazon Relational Database Service",
    usage_type_fragment="Multi-AZUsage:db.t4g.small",
    region="ap-south-1",
    detail="db.t4g.small, postgres, Multi-AZ",
)


@pytest.fixture
def store():
    """adnan's real RDS line: $40.74 over 485.1 hours across 3 periods."""
    with Store() as s:
        s.sql("""
            CREATE TABLE cur_lines AS SELECT * FROM (VALUES
                ('Amazon Relational Database Service',
                 'APS3-Multi-AZUsage:db.t4g.small', 'ap-south-1', 485.1, 40.74),
                ('Tax', 'APS3-Multi-AZUsage:db.t4g.small', 'ap-south-1', 0.0, 7.34),
                -- The same class in another region. It must not be summed in:
                -- a usage type carries a regional prefix, so matching the
                -- fragment alone conflates every region an account runs in.
                ('Amazon Relational Database Service',
                 'USE1-Multi-AZUsage:db.t4g.small', 'us-east-1', 9999.0, 999.00)
            ) AS t(product_code, usage_type, region, usage_amount,
                   net_amortized_cost)
        """)
        yield s


def test_the_real_number_is_billed_cost_not_a_full_month(store):
    """Two instances, three months. $40.74 / 3 / 2 = $6.79."""
    amount, _ = price(store, MULTI_AZ_SMALL, sharing=2, months=3)
    assert amount == pytest.approx(6.79, abs=0.01)


def test_it_never_exceeds_what_was_actually_spent(store):
    """A saving larger than the bill is arithmetic nobody can act on."""
    amount, _ = price(store, MULTI_AZ_SMALL, sharing=2, months=3)
    assert amount * 3 * 2 <= 40.74 + 0.01


def test_a_full_month_assumption_would_have_overstated_ninefold(store):
    """The competing report's method, kept as a reference point."""
    _, hourly_basis = price(store, MULTI_AZ_SMALL, sharing=2, months=3)
    list_style = (40.74 / 485.1) * HOURS_PER_MONTH

    assert list_style == pytest.approx(61.32, abs=0.1)
    assert "not on a full month" in hourly_basis


def test_resources_sharing_a_shape_do_not_each_claim_the_whole_line(store):
    alone, _ = price(store, MULTI_AZ_SMALL, sharing=1, months=3)
    shared, _ = price(store, MULTI_AZ_SMALL, sharing=2, months=3)
    assert shared == pytest.approx(alone / 2)


def test_tax_rows_do_not_inflate_the_hourly_rate(store):
    """Tax carries cost with no hours; including it would skew the rate."""
    _, basis = price(store, MULTI_AZ_SMALL, sharing=1, months=1)
    assert "$0.0840/hour" in basis


def test_another_region_is_not_summed_into_this_one(store):
    """A single-region account cannot tell these apart; every other kind can."""
    amount, _ = price(store, MULTI_AZ_SMALL, sharing=2, months=3)
    assert amount == pytest.approx(6.79, abs=0.01), "us-east-1 leaked in"


def test_a_shape_absent_from_the_bill_stays_unpriced(store):
    """No fallback to public pricing: AWS documents it as informational only,
    and on a discounted account it overstates every time."""
    missing = Shape(
        resource="x", service="RDS",
        usage_type_fragment="InstanceUsage:db.r6g.24xlarge", region="ap-south-1",
    )
    assert price(store, missing) is None
