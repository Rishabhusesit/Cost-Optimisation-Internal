"""Tests for counterfactual backtesting.

A backtest that agrees with its own estimate proves nothing on its own — the
same code produced both. So these check the replay against the fixture's
independently-computed ground truth, and check the guards that stop a
counterfactual claiming more than the spend it applies to.
"""

from __future__ import annotations

import duckdb
import pytest

from cloudlens.analyze import backtest, engine
from cloudlens.analyze.findings import Confidence, Finding, Risk, WasteClass
from cloudlens.fixtures import repo as repo_fixture
from cloudlens.fixtures import synth
from cloudlens.ingest import cur
from cloudlens.model import inventory, provenance, ratecard
from cloudlens.store import Store


@pytest.fixture(scope="session")
def estate(tmp_path_factory):
    root = tmp_path_factory.mktemp("backtest-estate")
    cur_path, truth = synth.generate(root / "cur")
    repo_path = repo_fixture.generate(root / "repo")
    return cur_path, repo_path, truth


@pytest.fixture
def context(estate):
    cur_path, repo_path, truth = estate
    with Store() as store:
        ingested = cur.ingest(store, str(cur_path))
        coverage = provenance.attribute(
            inventory.build(store, ingested.schema), repo_root=repo_path
        )
        findings = engine.run(
            store, attributions=coverage.attributions,
            months=len(ingested.billing_periods),
        )
        yield store, findings, ratecard.derive(store), truth


def _finding(findings, rule_id):
    return next(f for f in findings if f.rule_id == rule_id)


def _run(store, findings, card, rule_id):
    finding = _finding(findings, rule_id)
    return backtest.run(store, finding, finding.detail.get("_counterfactual"), card)


# --- the replay agrees with ground truth ------------------------------


def test_removal_replay_matches_planted_value(context):
    store, findings, card, truth = context
    result = _run(store, findings, card, "idle-elastic-ip")

    assert result.ran
    assert result.confidence is Confidence.MEASURED
    assert result.monthly_saved == pytest.approx(
        truth.planted_findings["idle-elastic-ip"], abs=0.01
    )


def test_replay_covers_every_billing_period(context):
    store, findings, card, _ = context
    result = _run(store, findings, card, "idle-elastic-ip")

    assert [p.billing_period for p in result.periods] == ["2026-06", "2026-07"]
    assert all(p.actual > p.counterfactual for p in result.periods)


def test_counterfactual_never_exceeds_the_actual_bill(context):
    """A saving that makes the bill bigger is a modelling error."""
    store, findings, card, _ = context
    for rule_id in ("idle-elastic-ip", "idle-nat-gateway", "gp2-to-gp3"):
        result = _run(store, findings, card, rule_id)
        for period in result.periods:
            assert period.counterfactual <= period.actual


def test_narrative_names_real_periods_and_amounts(context):
    """The sentence is the product: it has to be checkable."""
    store, findings, card, _ = context
    narrative = _run(store, findings, card, "idle-elastic-ip").narrative()

    assert "2026-06" in narrative and "2026-07" in narrative
    assert "would have been" in narrative
    assert "your own line items" in narrative


# --- reprice: measured beats derived ----------------------------------


def test_reprice_falls_back_to_the_published_ratio_and_says_so(context):
    """The account has no gp3 usage, so the replay cannot be measured."""
    store, findings, card, _ = context
    result = _run(store, findings, card, "gp2-to-gp3")

    assert result.ran
    assert result.confidence is Confidence.DERIVED
    assert any("published ratio" in c for c in result.caveats)
    assert any("never appeared in this account" in c for c in result.caveats)


def test_reprice_uses_an_observed_rate_when_one_exists(tmp_path):
    """A rate the customer has actually paid is evidence, not a model."""
    path = tmp_path / "with-gp3.parquet"
    con = duckdb.connect()
    con.execute(
        f"""
        COPY (
            SELECT '2026-07-01T00:00:00Z' AS "bill_billing_period_start_date",
                   'Usage' AS "line_item_line_item_type",
                   'AmazonEC2' AS "line_item_product_code",
                   'EBS:VolumeUsage.gp2' AS "line_item_usage_type",
                   'vol-legacy' AS "line_item_resource_id",
                   100.0 AS "line_item_usage_amount",
                   10.0 AS "line_item_unblended_cost"
            UNION ALL
            SELECT '2026-07-01T00:00:00Z', 'Usage', 'AmazonEC2',
                   'EBS:VolumeUsage.gp3', 'vol-modern', 100.0, 6.0
        ) TO '{path}' (FORMAT PARQUET)
        """
    )
    con.close()

    finding = Finding(
        id="gp2-001", rule_id="gp2-to-gp3", title="t",
        waste_class=WasteClass.PRICE, monthly_saving=2.0,
        confidence=Confidence.DERIVED, risk=Risk.LOW, evidence=[],
        blast_radius="b", rollback="r", failure_statement="f", fix="x",
        resource_id="vol-legacy", detail={"resource_id": "vol-legacy"},
    )
    spec = {
        "kind": "reprice",
        "match": "usage_type LIKE '%gp2%' AND resource_id = '{resource_id}'",
        "to_usage_type": "EBS:VolumeUsage.gp3",
        "from_usage_type": "EBS:VolumeUsage.gp2",
        "fallback_ratio": 0.8,
    }

    with Store() as store:
        cur.ingest(store, str(path))
        result = backtest.run(store, finding, spec, ratecard.derive(store))

    assert result.confidence is Confidence.MEASURED
    # gp2 cost $10 for 100 units; at the observed gp3 rate of 0.06 it is $6.
    assert result.total_saved == pytest.approx(4.0, abs=0.01)
    assert any("observed" in c for c in result.caveats)


# --- guards -----------------------------------------------------------


def test_rule_without_a_counterfactual_says_it_is_an_estimate(context):
    store, findings, card, _ = context
    result = _run(store, findings, card, "cross-az-transfer")

    assert not result.ran
    assert "estimate rather than a replay" in result.unavailable


def test_counterfactual_matching_nothing_is_reported(context):
    store, findings, card, _ = context
    finding = _finding(findings, "idle-elastic-ip")
    result = backtest.run(
        store, finding,
        {"kind": "remove", "match": "usage_type = 'does-not-exist'"}, card,
    )

    assert not result.ran
    assert "matched no billed line items" in result.unavailable


def test_saving_larger_than_the_spend_it_touches_is_refused(context):
    """The guard that stops a counterfactual inventing money."""
    store, findings, card, _ = context
    finding = _finding(findings, "idle-elastic-ip")

    # Reprice at a negative rate: the bill would drop by more than these lines
    # ever cost, which is arithmetically possible and physically nonsense.
    result = backtest.run(
        store, finding,
        {
            "kind": "reprice",
            "match": "usage_type LIKE '%ElasticIP%'",
            "to_usage_type": "nothing-real",
            "from_usage_type": "ElasticIP:IdleAddress",
            "fallback_ratio": -50.0,
        },
        card,
    )

    assert not result.ran
    assert "Refusing to report a saving larger" in result.unavailable


def test_unknown_kind_is_refused(context):
    store, findings, card, _ = context
    finding = _finding(findings, "idle-elastic-ip")
    result = backtest.run(store, finding, {"kind": "teleport", "match": "1=1"}, card)

    assert not result.ran
    assert "Unknown counterfactual kind" in result.unavailable


def test_unpriceable_reprice_is_refused(context):
    store, findings, card, _ = context
    finding = _finding(findings, "idle-elastic-ip")
    result = backtest.run(
        store, finding,
        {
            "kind": "reprice",
            "match": "usage_type LIKE '%ElasticIP%'",
            "to_usage_type": "never-seen",
        },
        card,
    )

    assert not result.ran
    assert "cannot be computed" in result.unavailable


def test_quotes_in_a_resource_id_cannot_break_the_query(context):
    """Interpolated values are quoted, not concatenated."""
    store, findings, card, _ = context
    finding = Finding(
        id="x-001", rule_id="r", title="t", waste_class=WasteClass.IDLE,
        monthly_saving=1.0, confidence=Confidence.MEASURED, risk=Risk.LOW,
        evidence=[], blast_radius="b", rollback="r", failure_statement="f",
        fix="x", resource_id="it's-a-quote", detail={},
    )
    result = backtest.run(
        store, finding,
        {"kind": "remove", "match": "resource_id = '{resource_id}'"}, card,
    )
    # Must fail cleanly on "no match", not raise a SQL syntax error.
    assert not result.ran
    assert "matched no billed line items" in result.unavailable


def test_run_all_covers_every_finding(context):
    store, findings, card, _ = context
    results = backtest.run_all(store, findings, card)

    assert set(results) == {f.id for f in findings}
    assert any(r.ran for r in results.values())
    assert any(not r.ran for r in results.values())
