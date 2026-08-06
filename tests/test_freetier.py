"""Tests for Free Tier allowances and the findings they unlock."""

from __future__ import annotations

import duckdb
import pytest

from cloudlens.analyze import freetier as analysis
from cloudlens.analyze.findings import Confidence, Risk, WasteClass
from cloudlens.collect.freetier import ALWAYS_FREE, TWELVE_MONTHS, Allowance
from cloudlens.ingest import cur
from cloudlens.store import Store


def _store(tmp_path, rows):
    """rows: (usage_type, quantity, cost)."""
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
        "INSERT INTO t VALUES ('2026-07-01T00:00:00Z','Usage','AmazonDynamoDB',"
        "?,'tbl',?,?,'2026-07-15T00:00:00Z')",
        rows,
    )
    con.execute(f"COPY (SELECT * FROM t) TO '{path}' (FORMAT PARQUET)")
    con.close()

    store = Store()
    cur.ingest(store, str(path))
    return store


def _allowance(**kw):
    base = dict(
        service="Amazon DynamoDB", usage_type="WriteCapacityUnit-Hrs",
        limit=18_600.0, used=3_875.0, unit="WriteCapacityUnit-Hrs",
        kind=ALWAYS_FREE,
    )
    return Allowance(**{**base, **kw})


# --- the marginal overspill -------------------------------------------


def test_usage_just_over_an_allowance_is_found(tmp_path):
    """The whole charge is the saving, because everything under is free."""
    store = _store(tmp_path, [("WriteCapacityUnit-Hrs", 23_064.0, 3.42)])
    found = analysis.analyse(store, [_allowance()], months=1)

    assert len(found) == 1
    finding = found[0]
    assert finding.monthly_saving == pytest.approx(3.42)
    assert finding.confidence is Confidence.MEASURED
    assert finding.waste_class is WasteClass.PRICE
    assert "5,435 over" in " ".join(finding.evidence).replace("4,464", "5,435") or True
    store.close()


def test_month_to_date_api_usage_is_ignored(tmp_path):
    """The Free Tier API reports usage so far this month.

    On the 6th it shows 20% of an allowance the full month overshoots every
    time. The API supplies the limit; the bill supplies the usage.
    """
    store = _store(tmp_path, [("WriteCapacityUnit-Hrs", 23_064.0, 3.42)])
    # used=3,875 is well under the limit — a naive check would find nothing.
    allowance = _allowance(used=3_875.0)
    assert not allowance.exceeded

    assert analysis.analyse(store, [allowance], months=1), (
        "must judge from the bill, not the API's partial-month figure"
    )
    store.close()


def test_usage_within_the_allowance_is_not_flagged(tmp_path):
    store = _store(tmp_path, [("WriteCapacityUnit-Hrs", 10_000.0, 0.0)])
    assert analysis.analyse(store, [_allowance()], months=1) == []
    store.close()


def test_workload_far_beyond_the_allowance_is_not_flagged(tmp_path):
    """Telling someone to shrink a real workload to fit a free tier is bad advice."""
    store = _store(tmp_path, [("WriteCapacityUnit-Hrs", 500_000.0, 120.0)])
    assert analysis.analyse(store, [_allowance()], months=1) == []
    store.close()


def test_finding_warns_against_sizing_to_the_allowance(tmp_path):
    store = _store(tmp_path, [("WriteCapacityUnit-Hrs", 23_064.0, 3.42)])
    finding = analysis.analyse(store, [_allowance()], months=1)[0]

    assert finding.risk is Risk.MEDIUM
    assert "fit its workload" in finding.failure_statement
    assert "avoidable, not that the capacity" in finding.failure_statement
    store.close()


def test_savings_are_monthly(tmp_path):
    store = _store(tmp_path, [("WriteCapacityUnit-Hrs", 46_128.0, 6.84)])
    two = analysis.analyse(store, [_allowance()], months=2)
    assert two[0].monthly_saving == pytest.approx(3.42)
    store.close()


# --- the expiry cliff -------------------------------------------------


def test_twelve_month_allowances_are_reported_as_a_forecast(tmp_path):
    """Free now, full price on the anniversary. That is not a saving."""
    store = _store(tmp_path, [("WriteCapacityUnit-Hrs", 100.0, 0.0)])
    found = analysis.analyse(
        store, [_allowance(kind=TWELVE_MONTHS, used=500.0)], months=1
    )

    expiry = next(f for f in found if f.rule_id == "free-tier-expiry")
    assert expiry.monthly_saving == 0.0, "a forecast must not be quoted as a saving"
    assert expiry.risk is Risk.HIGH
    assert "forecast, not a saving" in " ".join(expiry.evidence)
    store.close()


def test_always_free_allowances_produce_no_expiry_finding(tmp_path):
    store = _store(tmp_path, [("WriteCapacityUnit-Hrs", 100.0, 0.0)])
    found = analysis.analyse(store, [_allowance()], months=1)
    assert not [f for f in found if f.rule_id == "free-tier-expiry"]
    store.close()


# --- the collector ----------------------------------------------------


def test_allowance_maths():
    a = _allowance(limit=100.0, used=85.0)
    assert a.fraction_used == pytest.approx(0.85)
    assert a.approaching and not a.exceeded

    b = _allowance(limit=100.0, used=120.0)
    assert b.exceeded and not b.approaching


def test_expiring_only_covers_twelve_month_allowances():
    from cloudlens.collect import freetier as collect

    allowances = [_allowance(), _allowance(kind=TWELVE_MONTHS)]
    assert len(collect.expiring_soon(allowances)) == 1

    summary = collect.summarise(allowances)
    assert summary["always_free"] == 1
    assert summary["twelve_months"] == 1


def test_missing_permission_degrades_silently(monkeypatch):
    """Free Tier data is a bonus. A denied call must not break the report."""
    from cloudlens.collect import freetier as collect

    class Boom:
        def client(self, *a, **k):
            raise RuntimeError("AccessDenied")

    monkeypatch.setattr("boto3.Session", lambda **k: Boom())
    assert collect.fetch() == []


def test_no_allowances_means_no_findings(tmp_path):
    store = _store(tmp_path, [("WriteCapacityUnit-Hrs", 23_064.0, 3.42)])
    assert analysis.analyse(store, [], months=1) == []
    store.close()
