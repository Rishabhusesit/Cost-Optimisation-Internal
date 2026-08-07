"""Rules for charges that accrue for existing rather than for doing anything.

The App Runner rule is here because its first sibling was wrong in a way worth
keeping a test for: a public IPv4 rule that compared address-hours against
account-wide data transfer, so CloudFront bytes from an unrelated service
suppressed it. A comparison that decides whether a resource is idle has to
stay inside that resource.
"""

from __future__ import annotations

import pytest

from cloudlens.analyze import engine
from cloudlens.store import Store


@pytest.fixture
def store():
    with Store() as s:
        s.sql("""
            CREATE TABLE cur_lines AS SELECT * FROM (VALUES
                ('AWSAppRunner','USE1-AppRunner-Provisioned-GB-hours',
                 'svc/idle', 'us-east-1', 289.0, 2.38, '2026-08'),
                ('AWSAppRunner','USE1-AppRunner-Provisioned-GB-hours',
                 'svc/busy', 'us-east-1', 289.0, 2.38, '2026-08'),
                ('AWSAppRunner','USE1-AppRunner-vCPU-hours',
                 'svc/busy', 'us-east-1', 120.0, 4.00, '2026-08'),
                ('AmazonCloudFront','USE1-CloudFront-Out-Bytes',
                 'dist/x', 'us-east-1', 900.0, 0.00, '2026-08')
            ) AS t(product_code, usage_type, resource_id, region,
                   usage_amount, net_amortized_cost, billing_period)
        """)
        yield s


def _app_runner(store):
    found = engine.run(store, months=1)
    return [f for f in found if f.rule_id == "app-runner-provisioned-idle"]


def test_a_service_that_never_served_a_request_is_flagged(store):
    hits = _app_runner(store)
    assert [f.resource_id for f in hits] == ["svc/idle"]
    # float(): DuckDB types these literals DECIMAL, where a real CUR is DOUBLE.
    assert float(hits[0].monthly_saving) == pytest.approx(2.38)


def test_a_service_doing_work_is_left_alone(store):
    assert "svc/busy" not in {f.resource_id for f in _app_runner(store)}


def test_unrelated_traffic_does_not_suppress_the_finding(store):
    """The bug this rule's predecessor shipped with.

    900 GB of CloudFront egress sits in the same bill and says nothing about
    whether an App Runner service is idle. If it can mask the finding, the
    rule is comparing across resources.
    """
    assert _app_runner(store), "unrelated egress masked an idle service"
