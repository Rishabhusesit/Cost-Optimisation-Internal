"""Rules written after running seven real accounts instead of one.

The first fleet run found $7.56 on a $941/month account. Two causes, and
neither was a missing rule in the abstract sense — one rule had gone stale
against AWS's own renaming, and the largest line on the bill had nothing
looking at it at all.
"""

from __future__ import annotations

import pytest

from cloudlens.analyze import engine
from cloudlens.store import Store


def _rows(store, values, *, line_item_type="Usage"):
    """A bill with the columns every dialect carries.

    line_item_type and usage_start are included because rules legitimately
    read them; a fixture missing them tests the engine's skip path rather than
    the rule.
    """
    store.sql(f"""
        CREATE OR REPLACE TABLE cur_lines AS SELECT *,
            DATE '2026-08-01' AS usage_start,
            '{line_item_type}' AS line_item_type
        FROM (VALUES {values})
        AS t(product_code, usage_type, resource_id, region,
             usage_amount, net_amortized_cost, billing_period)
    """)


@pytest.fixture
def store():
    with Store() as s:
        yield s


def _ids(store):
    return {f.rule_id for f in engine.run(store, months=1)}


def test_the_current_name_for_an_unattached_address_is_caught(store):
    """AWS renamed this in February 2024 and the rule kept the old name.

    ElasticIP:IdleAddress became PublicIPv4:IdleAddress when AWS started
    charging for every public address. A real account holding 3,226 hours of
    unattached addresses returned nothing.
    """
    _rows(store, """
        ('Amazon Virtual Private Cloud','APS3-PublicIPv4:IdleAddress',
         'eipalloc-1','ap-south-1', 3226.5, 19.03, '2026-08')
    """)
    assert "idle-elastic-ip" in _ids(store)


def test_the_older_name_still_works(store):
    """Old bills still carry it, so widening must not break the original."""
    _rows(store, """
        ('Amazon Elastic Compute Cloud','APS3-ElasticIP:IdleAddress',
         'eipalloc-2','ap-south-1', 700.0, 3.50, '2026-07')
    """)
    assert "idle-elastic-ip" in _ids(store)


def test_graviton_is_quoted_only_where_arm_already_runs(store):
    """A number is worth quoting when the platform is proven on this bill."""
    _rows(store, """
        ('Amazon ECS','APS3-Fargate-vCPU-Hours:perCPU','svc','ap-south-1',
         19633.0, 986.02, '2026-08'),
        ('Amazon ECS','APS3-Fargate-ARM-vCPU-Hours:perCPU','svc2','ap-south-1',
         687.0, 19.32, '2026-08')
    """)
    found = [f for f in engine.run(store, months=1)
             if f.rule_id == "fargate-x86-to-graviton"]

    assert found, "ARM already runs here; the migration is real"
    assert float(found[0].monthly_saving) == pytest.approx(986.02 * 0.20, rel=1e-3)


def test_no_arm_anywhere_means_no_number(store):
    """Without arm64 images already building, 20% is a research project."""
    _rows(store, """
        ('Amazon ECS','APS3-Fargate-vCPU-Hours:perCPU','svc','ap-south-1',
         19633.0, 986.02, '2026-08')
    """)
    assert "fargate-x86-to-graviton" not in _ids(store)


def test_arm_spend_is_not_counted_as_migratable(store):
    """Charging a migration saving against already-migrated spend is double
    counting the same dollars."""
    _rows(store, """
        ('Amazon ECS','APS3-Fargate-vCPU-Hours:perCPU','a','ap-south-1',
         100.0, 100.00, '2026-08'),
        ('Amazon ECS','APS3-Fargate-ARM-vCPU-Hours:perCPU','b','ap-south-1',
         100.0, 500.00, '2026-08')
    """)
    found = [f for f in engine.run(store, months=1)
             if f.rule_id == "fargate-x86-to-graviton"]
    assert float(found[0].monthly_saving) == pytest.approx(20.00, rel=1e-3)


def test_eks_extended_support_is_read_off_the_bill(store):
    """AWS writes the word into the usage type, so this is stated not inferred.

    Priced at the run rate rather than the billed total — see
    tests/test_run_rate.py. One day of 24 penalty-hours at $0.50 is $12, which
    is $364.80 a month for as long as the cluster stays on the old version.
    """
    _rows(store, """
        ('Amazon EKS','USE1-AmazonEKS-Hours:extendedSupport','cl-1','us-east-1',
         24.0, 12.00, '2026-08')
    """)
    found = [f for f in engine.run(store, months=1)
             if f.rule_id == "eks-extended-support"]
    assert found
    assert float(found[0].monthly_saving) == pytest.approx(364.80, abs=1.0)
