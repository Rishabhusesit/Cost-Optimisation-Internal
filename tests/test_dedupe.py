"""Two findings must never claim the same money."""

from __future__ import annotations

import duckdb
import pytest

from cloudlens.analyze import dedupe
from cloudlens.analyze.findings import Confidence, Finding, Risk, WasteClass
from cloudlens.ingest import cur
from cloudlens.store import Store


def _store(tmp_path, rows):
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


def _finding(fid, rule_id, saving, **detail):
    return Finding(
        id=fid, rule_id=rule_id, title=fid, waste_class=WasteClass.IDLE,
        monthly_saving=saving, confidence=Confidence.MEASURED, risk=Risk.MEDIUM,
        evidence=[], blast_radius="b", rollback="r", failure_statement="f",
        fix="x", detail=detail,
    )


def test_claims_cannot_exceed_what_the_service_costs(tmp_path):
    """The real case: a dormant DynamoDB table and one over its free
    allowance are both true, both measured, and both about the same $3.87."""
    store = _store(tmp_path, [("Amazon DynamoDB", "WriteCapacityUnit-Hrs", 3.87)])

    kept, suppressed = dedupe.apply(store, [
        _finding("dormant-001", "service-with-no-activity", 3.41,
                 service="Amazon DynamoDB"),
        _finding("free-001", "free-tier-marginal-overspill", 3.23,
                 usage_type="WriteCapacityUnit-Hrs"),
        _finding("free-002", "free-tier-marginal-overspill", 0.64,
                 usage_type="ReadCapacityUnit-Hrs"),
    ], months=1)

    total = sum(f.monthly_saving for f in kept)
    assert total <= 3.87 + 0.01, f"claimed {total} against a $3.87 service"
    assert suppressed
    store.close()


def test_the_more_fundamental_finding_wins(tmp_path):
    """No point resizing something you are being told to delete."""
    store = _store(tmp_path, [("Amazon DynamoDB", "WriteCapacityUnit-Hrs", 3.87)])

    kept, _ = dedupe.apply(store, [
        _finding("free-001", "free-tier-marginal-overspill", 3.87,
                 usage_type="WriteCapacityUnit-Hrs"),
        _finding("dormant-001", "service-with-no-activity", 3.41,
                 service="Amazon DynamoDB"),
    ], months=1)

    assert [f.id for f in kept] == ["dormant-001"]
    store.close()


def test_exhausted_budget_suppression_explains_itself(tmp_path):
    """Equal precedence, no budget left: the reason is arithmetic."""
    store = _store(tmp_path, [("Amazon DynamoDB", "WriteCapacityUnit-Hrs", 3.87)])
    _, suppressed = dedupe.apply(store, [
        _finding("free-001", "free-tier-marginal-overspill", 3.87,
                 usage_type="WriteCapacityUnit-Hrs"),
        _finding("free-002", "free-tier-marginal-overspill", 3.23,
                 usage_type="ReadCapacityUnit-Hrs"),
    ], months=1)

    assert "already fully claimed" in suppressed[0].reason
    assert "larger than the spend" in suppressed[0].reason
    store.close()


def test_equal_precedence_findings_are_trimmed_not_dropped(tmp_path):
    """Two findings of the same kind can share a service; the second is
    trimmed to what is left rather than suppressed."""
    store = _store(tmp_path, [("Amazon DynamoDB", "WriteCapacityUnit-Hrs", 10.0)])

    kept, _ = dedupe.apply(store, [
        _finding("free-001", "free-tier-marginal-overspill", 8.0,
                 usage_type="WriteCapacityUnit-Hrs"),
        _finding("free-002", "free-tier-marginal-overspill", 5.0,
                 usage_type="ReadCapacityUnit-Hrs"),
    ], months=1)

    assert sum(f.monthly_saving for f in kept) == pytest.approx(10.0)
    trimmed = next(f for f in kept if f.id == "free-002")
    assert trimmed.monthly_saving == pytest.approx(2.0)
    store.close()


def test_a_weaker_finding_is_suppressed_not_trimmed(tmp_path):
    """Trimming would leave 'delete it' and 'resize it for the remaining
    $0.46' side by side — contradictory advice dressed up as arithmetic."""
    store = _store(tmp_path, [("Amazon DynamoDB", "WriteCapacityUnit-Hrs", 10.0)])

    kept, suppressed = dedupe.apply(store, [
        _finding("dormant-001", "service-with-no-activity", 8.0,
                 service="Amazon DynamoDB"),
        _finding("free-001", "free-tier-marginal-overspill", 5.0,
                 usage_type="WriteCapacityUnit-Hrs"),
    ], months=1)

    assert [f.id for f in kept] == ["dormant-001"]
    assert "no point acting on this one" in suppressed[0].reason
    store.close()


def test_findings_about_different_services_are_untouched(tmp_path):
    store = _store(tmp_path, [
        ("Amazon DynamoDB", "WriteCapacityUnit-Hrs", 4.0),
        ("AWS App Runner", "Provisioned-GB-hours", 12.0),
    ])

    kept, suppressed = dedupe.apply(store, [
        _finding("a", "service-with-no-activity", 4.0, service="Amazon DynamoDB"),
        _finding("b", "service-with-no-activity", 12.0, service="AWS App Runner"),
    ], months=1)

    assert len(kept) == 2
    assert suppressed == []
    store.close()


def test_headline_findings_are_never_suppressed(tmp_path):
    """They claim no money, so they cannot overlap with anything."""
    store = _store(tmp_path, [("Amazon DynamoDB", "WriteCapacityUnit-Hrs", 1.0)])

    kept, _ = dedupe.apply(store, [
        _finding("headline", "account-appears-dormant", 0.0,
                 service="Amazon DynamoDB"),
        _finding("dormant-001", "service-with-no-activity", 1.0,
                 service="Amazon DynamoDB"),
    ], months=1)

    assert {f.id for f in kept} == {"headline", "dormant-001"}
    store.close()


def test_findings_without_a_service_pass_through(tmp_path):
    """We cannot reason about overlap we cannot see, so we do not try."""
    store = _store(tmp_path, [("Amazon DynamoDB", "WriteCapacityUnit-Hrs", 1.0)])
    kept, _ = dedupe.apply(store, [_finding("x", "cross-az-transfer", 99.0)], months=1)
    assert len(kept) == 1
    assert kept[0].monthly_saving == 99.0
    store.close()
