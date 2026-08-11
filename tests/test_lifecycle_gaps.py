"""Things that accumulate because nothing was set to remove them.

Both were on a list of cost recommendations written by an engineer who knew
the system, and neither was covered: build residue in ECR, and metrics nobody
watches. Between them they are about $28/month on the account the list was
written for, and they grow.
"""

from __future__ import annotations

import pytest

from cloudlens.analyze import lifecycle_gaps
from cloudlens.analyze.lifecycle_gaps import UnwatchedMetrics, UntaggedImages
from cloudlens.store import Store


@pytest.fixture
def store():
    """adnan's real lines: ECR storage and custom metrics."""
    with Store() as s:
        s.sql("""
            CREATE TABLE cur_lines AS SELECT * FROM (VALUES
                ('Amazon EC2 Container Registry','APS3-TimedStorage-ByteHrs',
                 'ap-south-1', 168.9, 16.89),
                ('AmazonCloudWatch','APS3-CW:MetricsUsage',
                 'ap-south-1', 993.8, 82.08)
            ) AS t(product_code, usage_type, region, usage_amount,
                   net_amortized_cost)
        """)
        yield s


def _images(gb=9.78):
    return UntaggedImages(region="ap-south-1", gigabytes=gb, images=27,
                          repositories=9, repositories_without_policy=4)


def _metrics():
    return UnwatchedMetrics(region="ap-south-1",
                            namespaces=("ECS/ContainerInsights",),
                            metric_names=32, alarms_configured=19)


def test_untagged_images_are_priced_at_the_accounts_own_ecr_rate(store):
    found = [f for f in lifecycle_gaps.analyse(store, [_images()], [], months=3)
             if f.rule_id == "untagged-container-images"]
    assert len(found) == 1
    # $16.89 / 168.9 GB-months = $0.10/GB-month, times 9.78 GB.
    assert float(found[0].monthly_saving) == pytest.approx(0.978, abs=0.01)


def test_a_repository_with_nothing_untagged_produces_nothing(store):
    assert lifecycle_gaps.analyse(store, [_images(gb=0.0)], [], months=3) == []


def test_unwatched_metrics_are_bounded_not_measured(store):
    """An alarm proves a metric is watched. No alarm does not prove it is
    ignored — a dashboard leaves nothing we can query."""
    found = [f for f in lifecycle_gaps.analyse(store, [], [_metrics()], months=3)
             if f.rule_id == "custom-metrics-no-alarm"]
    assert found[0].confidence.value == "bounded"
    assert "dashboard" in found[0].failure_statement


def test_the_metric_finding_says_how_many_alarms_exist(store):
    """Nineteen alarms and none on these metrics is a stronger statement than
    'no alarms', which would read as a monitoring gap rather than a cost one."""
    found = lifecycle_gaps.analyse(store, [], [_metrics()], months=3)
    assert "19 alarm(s)" in " ".join(found[0].evidence)


def test_aws_own_metrics_are_never_counted():
    """AWS namespaces are free, so an unwatched AWS/EC2 metric costs nothing."""
    from unittest.mock import MagicMock

    cw = MagicMock()
    cw.get_paginator.side_effect = lambda name: MagicMock(
        paginate=lambda **k: [
            {"MetricAlarms": []} if name == "describe_alarms"
            else {"Metrics": [{"Namespace": "AWS/EC2", "MetricName": "CPUUtilization"}]}
        ]
    )
    session = MagicMock()
    session.client.return_value = cw
    with pytest.MonkeyPatch().context() as patch:
        patch.setattr("boto3.Session", lambda **k: session)
        assert lifecycle_gaps.probe_metrics(regions=("us-east-1",)) == []


def test_a_bill_without_the_line_prices_nothing(store):
    """No ECR charge on the bill means no figure, rather than a guessed one."""
    elsewhere = UntaggedImages(region="eu-west-1", gigabytes=50.0, images=10,
                               repositories=2, repositories_without_policy=2)
    assert [f for f in lifecycle_gaps.analyse(store, [elsewhere], [], months=3)
            if f.rule_id == "untagged-container-images"] == []
