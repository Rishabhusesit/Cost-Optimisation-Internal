"""Tests for activity probing and dormancy.

The bill says what you are provisioned for; only CloudWatch says whether
anything used it. These check that the distinction is kept, and that absence of
a measurement is never reported as absence of activity.
"""

from __future__ import annotations

import duckdb
import pytest

from cloudlens.analyze import dormant
from cloudlens.analyze.findings import Confidence, Risk, WasteClass
from cloudlens.collect.activity import Activity
from cloudlens.ingest import cur
from cloudlens.store import Store


def _store(tmp_path, rows):
    """rows: (product_code, usage_type, cost)."""
    path = tmp_path / "bill.parquet"
    con = duckdb.connect()
    con.execute(
        'CREATE TABLE t("bill_billing_period_start_date" VARCHAR, '
        '"line_item_line_item_type" VARCHAR, "line_item_product_code" VARCHAR, '
        '"line_item_usage_type" VARCHAR, "line_item_resource_id" VARCHAR, '
        '"line_item_usage_amount" DOUBLE, "line_item_unblended_cost" DOUBLE, '
        '"line_item_usage_start_date" VARCHAR)'
    )
    con.executemany(
        "INSERT INTO t VALUES ('2026-07-01T00:00:00Z','Usage',?,?,'r',1.0,?,"
        "'2026-07-15T00:00:00Z')",
        rows,
    )
    con.execute(f"COPY (SELECT * FROM t) TO '{path}' (FORMAT PARQUET)")
    con.close()
    store = Store()
    cur.ingest(store, str(path))
    return store


def _idle(service, metric="RequestCount"):
    return Activity(service=service, metric=metric, value=0.0, window_days=30)


def _busy(service, value=5000.0, metric="Invocations"):
    return Activity(service=service, metric=metric, value=value, window_days=30)


def _unmeasurable(service):
    return Activity(service=service, metric="RequestCount", value=None, window_days=30)


# --- the finding the bill cannot produce ------------------------------


def test_service_with_no_activity_is_flagged(tmp_path):
    store = _store(tmp_path, [("AWS App Runner", "Provisioned-GB-hours", 12.0)])
    findings, _ = dormant.analyse(store, [_idle("AWS App Runner")], months=1)

    finding = next(f for f in findings if f.rule_id == "service-with-no-activity")
    assert finding.monthly_saving == pytest.approx(12.0)
    assert finding.confidence is Confidence.MEASURED
    assert finding.waste_class is WasteClass.IDLE
    assert finding.risk is Risk.HIGH
    store.close()


def test_busy_service_is_not_flagged(tmp_path):
    store = _store(tmp_path, [("AWS Lambda", "Request", 5.0)])
    findings, verdict = dormant.analyse(store, [_busy("AWS Lambda")], months=1)

    assert [f for f in findings if f.rule_id == "service-with-no-activity"] == []
    assert verdict.dormant_spend == 0.0
    store.close()


def test_unmeasurable_service_is_not_called_idle(tmp_path):
    """Absence of a measurement is not absence of activity."""
    store = _store(tmp_path, [("Amazon Q", "Requests", 19.0)])
    findings, verdict = dormant.analyse(store, [_unmeasurable("Amazon Q")], months=1)

    assert findings == []
    assert verdict.measured_spend == 0.0
    assert verdict.dormant_spend == 0.0
    store.close()


def test_saving_is_the_whole_charge(tmp_path):
    """If nothing uses it, its configuration is beside the point."""
    store = _store(tmp_path, [("AWS App Runner", "Provisioned-GB-hours", 40.0)])
    findings, _ = dormant.analyse(store, [_idle("AWS App Runner")], months=1)
    assert findings[0].monthly_saving == pytest.approx(40.0)
    store.close()


def test_savings_are_monthly(tmp_path):
    store = _store(tmp_path, [("AWS App Runner", "Provisioned-GB-hours", 24.0)])
    findings, _ = dormant.analyse(store, [_idle("AWS App Runner")], months=2)
    assert findings[0].monthly_saving == pytest.approx(12.0)
    store.close()


# --- the account-level verdict ----------------------------------------


def test_a_mostly_dormant_account_gets_one_headline(tmp_path):
    store = _store(tmp_path, [
        ("AWS App Runner", "Provisioned-GB-hours", 12.0),
        ("Amazon DynamoDB", "WriteCapacityUnit-Hrs", 4.0),
    ])
    findings, verdict = dormant.analyse(
        store, [_idle("AWS App Runner"), _idle("Amazon DynamoDB")], months=1
    )

    assert verdict.account_looks_dormant
    headline = findings[0]
    assert headline.rule_id == "account-appears-dormant"
    assert "whether it should exist" in " ".join(headline.evidence)


def test_the_headline_claims_no_saving_of_its_own(tmp_path):
    """It describes the same money as the findings beneath it."""
    store = _store(tmp_path, [
        ("AWS App Runner", "Provisioned-GB-hours", 12.0),
        ("Amazon DynamoDB", "WriteCapacityUnit-Hrs", 4.0),
    ])
    findings, _ = dormant.analyse(
        store, [_idle("AWS App Runner"), _idle("Amazon DynamoDB")], months=1
    )

    headline = findings[0]
    assert headline.monthly_saving == 0.0
    others = sum(f.monthly_saving for f in findings[1:])
    assert others == pytest.approx(16.0)


def test_the_headline_states_how_little_could_be_measured(tmp_path):
    """'100% of measurable spend' over a tiny denominator reads far stronger
    than it is, so the denominator is stated too."""
    store = _store(tmp_path, [
        ("AWS App Runner", "Provisioned-GB-hours", 10.0),
        ("Amazon DynamoDB", "WriteCapacityUnit-Hrs", 4.0),
        ("Amazon Virtual Private Cloud", "ClientVPN-EndpointHours", 137.0),
    ])
    findings, verdict = dormant.analyse(
        store, [_idle("AWS App Runner"), _idle("Amazon DynamoDB")], months=1
    )

    assert verdict.measurable_fraction < 0.15
    evidence = " ".join(findings[0].evidence)
    assert "we could only measure" in evidence.lower()
    assert "$151.00" in evidence  # the full bill, not just the measured part
    store.close()


def test_one_idle_service_is_not_an_account_verdict(tmp_path):
    """A single dormant service is a finding, not a conclusion about the account."""
    store = _store(tmp_path, [
        ("AWS App Runner", "Provisioned-GB-hours", 12.0),
        ("AWS Lambda", "Request", 20.0),
    ])
    findings, _ = dormant.analyse(
        store, [_idle("AWS App Runner"), _busy("AWS Lambda")], months=1
    )
    assert not [f for f in findings if f.rule_id == "account-appears-dormant"]
    store.close()


def test_failure_statement_admits_what_idle_cannot_prove(tmp_path):
    store = _store(tmp_path, [("AWS App Runner", "Provisioned-GB-hours", 12.0)])
    findings, _ = dormant.analyse(store, [_idle("AWS App Runner")], months=1)

    statement = findings[0].failure_statement
    assert "not proof" in statement
    assert "disaster-recovery" in statement.lower()
    store.close()


def test_no_activity_data_produces_no_findings(tmp_path):
    """A denied CloudWatch permission must not invent dormancy."""
    store = _store(tmp_path, [("AWS App Runner", "Provisioned-GB-hours", 12.0)])
    findings, verdict = dormant.analyse(store, [], months=1)

    assert findings == []
    assert not verdict.account_looks_dormant
    store.close()


# --- the aggregation bug that recommended deleting a live fleet -------


def test_metric_query_fans_out_across_the_dimension():
    """CloudWatch does no implicit aggregation.

    `get_metric_statistics` with no dimensions matches only the dimensionless
    series, which for AWS/EC2 does not exist — so five busy instances returned
    zero and the tool recommended deleting a production fleet. The query must
    SEARCH across the dimension and sum.
    """
    import datetime as dt

    import boto3
    from botocore.stub import ANY, Stubber

    from cloudlens.collect.activity import _sum_metric

    session = boto3.Session(
        aws_access_key_id="x", aws_secret_access_key="y", region_name="ap-south-1"
    )
    client = session.client("cloudwatch", region_name="ap-south-1")

    captured = {}

    with Stubber(client) as stubber:
        stubber.add_response(
            "list_metrics",
            {"Metrics": [{"Namespace": "AWS/EC2", "MetricName": "NetworkIn"}]},
            {"Namespace": "AWS/EC2", "MetricName": "NetworkIn"},
        )
        stubber.add_response(
            "get_metric_data",
            {"MetricDataResults": [{"Id": "total", "Values": [1.0e9, 8.0e9]}]},
            {
                "MetricDataQueries": ANY,
                "StartTime": ANY,
                "EndTime": ANY,
                "ScanBy": "TimestampAscending",
            },
        )

        class OneClient:
            def client(self, *a, **k):
                return client

        end = dt.datetime.now(dt.timezone.utc)
        value = _sum_metric(
            OneClient(), "ap-south-1", "AWS/EC2", "NetworkIn",
            end - dt.timedelta(days=30), end, 30, "InstanceId",
        )

    assert value == pytest.approx(9.0e9), "must sum every instance, not one series"
    del captured


def test_absent_metric_is_unmeasurable_not_idle():
    """No published metric means the service is not here, so we know nothing."""
    import datetime as dt

    import boto3
    from botocore.stub import Stubber

    from cloudlens.collect.activity import _sum_metric

    session = boto3.Session(
        aws_access_key_id="x", aws_secret_access_key="y", region_name="eu-west-1"
    )
    client = session.client("cloudwatch", region_name="eu-west-1")

    with Stubber(client) as stubber:
        stubber.add_response(
            "list_metrics", {"Metrics": []},
            {"Namespace": "AWS/EC2", "MetricName": "NetworkIn"},
        )

        class OneClient:
            def client(self, *a, **k):
                return client

        end = dt.datetime.now(dt.timezone.utc)
        value = _sum_metric(
            OneClient(), "eu-west-1", "AWS/EC2", "NetworkIn",
            end - dt.timedelta(days=30), end, 30, "InstanceId",
        )

    assert value is None, "absence of a metric is not evidence of idleness"


def test_unknown_regions_never_produce_an_idle_claim():
    """Probing a guessed region list and finding nothing reads exactly like
    finding no activity. With no regions, every service is unmeasurable."""
    from cloudlens.collect import activity

    probed = activity.probe(["AWS Lambda", "Amazon DynamoDB"], regions=())
    assert probed
    assert all(not a.measured for a in probed)
    assert all(not a.idle for a in probed)
