"""NAT gateways and load balancers that bill by the hour and carry nothing.

These were the largest unexamined items across the test accounts — $177/month
of NAT on one, $67/month of load balancers on another — and invisible to every
bill-only rule, because a busy NAT gateway and a dead one produce the same
hourly line.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from cloudlens.analyze import idle_infra
from cloudlens.store import Store


def _cw(series: dict[str, list], all_metrics: dict[str, list]):
    cw = MagicMock()

    def list_metrics(**kwargs):
        key = kwargs.get("MetricName")
        if key is None:
            return {"Metrics": all_metrics.get("any", [])}
        return {"Metrics": series.get(key, [])}

    cw.list_metrics.side_effect = list_metrics
    cw.get_metric_statistics.return_value = {"Datapoints": [{"Sum": 0.0}]}
    return cw


def test_a_metric_that_never_emitted_reads_as_zero_not_as_blindness():
    """CloudWatch publishes no series for a metric that never had a datapoint.

    A load balancer that has never carried a flow therefore has no
    ActiveFlowCount at all. Reading that as "cannot observe" hides exactly the
    resource being looked for — one real NLB emitted 49 other metrics and not
    that one.
    """
    cw = _cw(series={}, all_metrics={"any": [{"MetricName": "ProcessedPackets"}]})
    assert idle_infra._total(cw, "AWS/NetworkELB", "ActiveFlowCount",
                             "LoadBalancer", "net/x") == 0.0


def test_a_resource_emitting_nothing_at_all_is_unobservable():
    """The opposite error, and the one that deletes live production."""
    cw = _cw(series={}, all_metrics={"any": []})
    assert idle_infra._total(cw, "AWS/NetworkELB", "ActiveFlowCount",
                             "LoadBalancer", "net/x") is None


@pytest.fixture
def store():
    """One NAT line: $177.26 across 2 gateways over 1 month."""
    with Store() as s:
        s.sql("""
            CREATE TABLE cur_lines AS SELECT * FROM (VALUES
                ('EC2 - Other', 'NatGateway-Hours', 'us-east-1', 1440.0, 177.26)
            ) AS t(product_code, usage_type, region, usage_amount,
                   net_amortized_cost)
        """)
        yield s


def test_an_idle_gateway_is_priced_against_its_share_of_the_line(store):
    idle = [idle_infra.Idle(
        kind="NAT gateway", resource="nat-dead", region="us-east-1",
        measured=0.0, unit="GB out",
        usage_type_fragment="NatGateway-Hours", population=2,
    )]
    found = idle_infra.analyse(store, idle, months=1)

    assert len(found) == 1
    assert found[0].monthly_saving == pytest.approx(177.26 / 2, abs=0.01)


def test_it_says_what_it_would_break(store):
    """Deleting a NAT gateway fails as a timeout, which is worth warning about."""
    idle = [idle_infra.Idle(
        kind="NAT gateway", resource="nat-dead", region="us-east-1",
        measured=0.0, unit="GB out",
        usage_type_fragment="NatGateway-Hours", population=1,
    )]
    found = idle_infra.analyse(store, idle, months=1)

    assert "timeout" in found[0].blast_radius
    assert "failover" in found[0].failure_statement


def test_a_shape_absent_from_the_bill_produces_no_finding(store):
    idle = [idle_infra.Idle(
        kind="load balancer", resource="lb", region="eu-west-1",
        measured=0.0, unit="requests",
        usage_type_fragment="LoadBalancerUsage", population=1,
    )]
    assert idle_infra.analyse(store, idle, months=1) == []
