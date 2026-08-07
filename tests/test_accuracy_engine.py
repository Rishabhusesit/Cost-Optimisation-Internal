"""Tests for the accuracy engine.

Every assertion is against the fixture's independently-computed ground truth,
never against whatever the implementation happens to return.
"""

from __future__ import annotations

import pytest

from cloudlens.fixtures import synth
from cloudlens.ingest import cur
from cloudlens.model import ratecard, reconcile
from cloudlens.schema import Dialect
from cloudlens.store import Store


@pytest.fixture(
    scope="session",
    params=[Dialect.V2, Dialect.LEGACY],
    ids=["cur_v2", "cur_legacy"],
)
def synthetic_cur(request, tmp_path_factory):
    """Generate each dialect once per session — writing parquet is the slow part."""
    out = tmp_path_factory.mktemp(f"cur-{request.param.value}")
    return synth.generate(out, dialect=request.param)


@pytest.fixture
def cur_fixture(synthetic_cur):
    """A fresh store per test over the shared CUR file."""
    path, truth = synthetic_cur
    store = Store()
    ingested = cur.ingest(store, str(path))
    yield store, ingested, truth
    store.close()


# --- dialect detection ------------------------------------------------


def test_detects_dialect(cur_fixture):
    _, ingested, _ = cur_fixture
    assert ingested.schema.dialect in (Dialect.V2, Dialect.LEGACY)
    # 9 daily usage types x 30 days + 6 monthly fee/tax/credit rows, x 2 periods
    assert ingested.row_count == 4290
    assert ingested.billing_periods == ["2026-06", "2026-07"]


def test_rejects_non_cur_data(tmp_path):
    import duckdb

    path = tmp_path / "not-a-cur.parquet"
    con = duckdb.connect()
    con.execute(f"COPY (SELECT 1 AS a, 2 AS b) TO '{path}' (FORMAT PARQUET)")
    con.close()

    with Store() as store, pytest.raises(ValueError, match="does not look like"):
        cur.ingest(store, str(path))


# --- reconciliation ---------------------------------------------------


def test_billed_total_matches_invoice(cur_fixture):
    store, _, truth = cur_fixture
    result = reconcile.reconcile(store, expected_totals=truth.invoice_totals)

    assert result.verdict is reconcile.Verdict.PASS
    assert result.figures_are_trustworthy
    for period in result.periods:
        assert period.delta == pytest.approx(0.0, abs=1e-6)


def test_gate_fails_when_totals_disagree(cur_fixture):
    store, _, truth = cur_fixture
    wrong = {p: v * 1.10 for p, v in truth.invoice_totals.items()}  # 10% out

    result = reconcile.reconcile(store, expected_totals=wrong)

    assert result.verdict is reconcile.Verdict.FAIL
    assert not result.figures_are_trustworthy
    assert len(result.failures) == 2


def test_no_invoice_means_no_claim(cur_fixture):
    """Without a reference we must say so, not assume we are right."""
    store, _, _ = cur_fixture
    result = reconcile.reconcile(store)

    assert result.verdict is reconcile.Verdict.NO_REFERENCE
    assert not result.figures_are_trustworthy


def test_tolerance_band_absorbs_rounding(cur_fixture):
    store, _, truth = cur_fixture
    slightly_off = {p: v * 1.002 for p, v in truth.invoice_totals.items()}  # 0.2%

    result = reconcile.reconcile(store, expected_totals=slightly_off, tolerance=0.005)
    assert result.verdict is reconcile.Verdict.PASS


def test_failure_reports_charge_type_breakdown(cur_fixture):
    """A failing gate must be diagnosable, not just a red light."""
    store, _, truth = cur_fixture
    wrong = {p: v * 2 for p, v in truth.invoice_totals.items()}

    result = reconcile.reconcile(store, expected_totals=wrong)
    breakdown = result.failures[0].charge_type_breakdown

    assert "Tax" in breakdown
    assert "SavingsPlanRecurringFee" in breakdown
    assert breakdown["Tax"] > 0


# --- amortization: the double-count trap ------------------------------


def test_amortized_total_matches_ground_truth(cur_fixture):
    """The formula must claim each line item exactly once."""
    store, _, truth = cur_fixture
    rows = store.rows(
        f"SELECT billing_period, SUM(net_amortized_cost) FROM {cur.LINES} "
        "GROUP BY 1 ORDER BY 1"
    )
    for period, amortized in rows:
        assert amortized == pytest.approx(truth.net_amortized_totals[period], abs=1e-6)


def test_savings_plan_commitment_is_counted_exactly_once(cur_fixture):
    """The classic CUR bug: adding SP effective cost on top of the full
    recurring fee, so every commitment-covered hour is paid for twice.

    Correct: covered usage carries the amortized commitment ($151.20 net), and
    the recurring fee contributes only the *unused* remainder ($20).
    Wrong: $151.20 + the whole $200 fee = $351.20.
    """
    store, _, _ = cur_fixture
    keep = 1 - synth.EDP_DISCOUNT

    ours = store.scalar(
        f"""
        SELECT SUM(net_amortized_cost) FROM {cur.LINES}
        WHERE billing_period = '2026-06'
          AND line_item_type LIKE 'SavingsPlan%'
        """
    )
    double_counted = (180.0 * keep) + 200.0

    assert ours == pytest.approx(180.0 * keep + 20.0, abs=1e-6)
    assert ours < double_counted

    # Covered usage is billed $0 unblended — the cost lives only in the
    # effective-cost column, so anyone reading unblended alone understates it.
    covered_unblended, covered_amortized = store.one(
        f"""
        SELECT SUM(unblended_cost), SUM(net_amortized_cost) FROM {cur.LINES}
        WHERE billing_period = '2026-06'
          AND line_item_type = 'SavingsPlanCoveredUsage'
        """
    )
    assert covered_unblended == pytest.approx(0.0, abs=1e-9)
    assert covered_amortized == pytest.approx(180.0 * keep, abs=1e-6)


def test_negation_and_upfront_rows_contribute_nothing(cur_fixture):
    store, _, _ = cur_fixture
    negation = store.scalar(
        f"SELECT SUM(net_amortized_cost) FROM {cur.LINES} "
        "WHERE line_item_type = 'SavingsPlanNegation'"
    )
    assert negation == pytest.approx(0.0, abs=1e-9)


def test_unused_commitment_is_still_counted(cur_fixture):
    """Unused Savings Plan commitment is real money and nothing else claims it."""
    store, _, _ = cur_fixture
    unused = store.scalar(
        f"SELECT SUM(net_amortized_cost) FROM {cur.LINES} "
        "WHERE line_item_type = 'SavingsPlanRecurringFee' "
        "AND billing_period = '2026-06'"
    )
    assert unused == pytest.approx(20.0, abs=1e-6)  # 200 committed - 180 used


# --- rate card --------------------------------------------------------


def test_derived_rates_match_ground_truth(cur_fixture):
    store, _, truth = cur_fixture
    card = ratecard.derive(store, billing_period="2026-06")

    for (product, usage_type), expected in truth.effective_rates.items():
        rate = card.lookup(product, usage_type)
        assert rate is not None, f"no rate derived for {product}/{usage_type}"
        assert rate.effective_rate == pytest.approx(expected, rel=1e-9)


def test_rates_are_below_list_price(cur_fixture):
    """The whole point: this customer does not pay list."""
    store, _, _ = cur_fixture
    card = ratecard.derive(store, billing_period="2026-06")

    rate = card.lookup("AmazonEC2", "BoxUsage:m5.xlarge")
    list_price = 138.24 / 720.0
    assert rate.effective_rate < list_price
    assert rate.effective_rate == pytest.approx(
        list_price * (1 - synth.EDP_DISCOUNT), rel=1e-9
    )


def test_non_usage_rows_never_reach_the_rate_card(cur_fixture):
    """Tax, credits and refunds must not distort derived rates."""
    store, _, _ = cur_fixture
    card = ratecard.derive(store)

    assert all(r.usage_type != "Tax" for r in card.rates)
    # The EC2 credit row shares a usage type with real usage; the rate must
    # still reflect usage only.
    rate = card.lookup("AmazonEC2", "BoxUsage:m5.xlarge")
    assert rate.effective_rate == pytest.approx(
        (138.24 * (1 - synth.EDP_DISCOUNT)) / 720.0, rel=1e-9
    )


def test_lookup_narrows_by_dimension(cur_fixture):
    store, _, _ = cur_fixture
    card = ratecard.derive(store)

    hit = card.lookup(
        "AmazonEC2", "BoxUsage:m5.xlarge", region="us-east-1", instance_type="m5.xlarge"
    )
    assert hit is not None
    assert card.lookup("AmazonEC2", "BoxUsage:m5.xlarge", region="eu-west-1") is not None
    assert card.lookup("AmazonEC2", "NoSuchUsageType") is None


def test_effective_discount_is_recovered(cur_fixture):
    store, _, truth = cur_fixture
    discount = ratecard.effective_discount(store, billing_period="2026-06")
    assert discount == pytest.approx(truth.edp_discount, rel=1e-9)


def test_rate_confidence_is_marked(cur_fixture):
    store, _, _ = cur_fixture
    card = ratecard.derive(store)
    assert card.rates, "expected at least one derived rate"
    assert all(r.confidence in tuple(ratecard.RateConfidence) for r in card.rates)


# --- columns that exist but carry no data (found by a real CUR) --------


def test_all_null_net_columns_are_treated_as_absent(tmp_path):
    """AWS emits net_* on every CUR whether or not they are populated.

    An account with no enterprise discount gets `line_item_net_unblended_cost`
    as a column of pure NULLs. Reading presence as usability made a real bill
    total $0.00 and report a 100% discount off public pricing.
    """
    import duckdb

    path = tmp_path / "no-edp.parquet"
    con = duckdb.connect()
    con.execute(
        f"""
        COPY (SELECT
            '2026-08-01T00:00:00Z'  AS "bill_billing_period_start_date",
            'Usage'                 AS "line_item_line_item_type",
            'AmazonEC2'             AS "line_item_product_code",
            'BoxUsage:m5.large'     AS "line_item_usage_type",
            'i-0abc'                AS "line_item_resource_id",
            100.0                   AS "line_item_usage_amount",
            38.68                   AS "line_item_unblended_cost",
            CAST(NULL AS DOUBLE)    AS "line_item_net_unblended_cost"
        ) TO '{path}' (FORMAT PARQUET)
        """
    )
    con.close()

    with Store() as store:
        ingested = cur.ingest(store, str(path))

        assert not ingested.schema.has_net_columns, (
            "a column of NULLs must be treated as absent"
        )
        billed = store.scalar(f"SELECT SUM(billed_cost) FROM {cur.LINES}")
        assert billed == pytest.approx(38.68), "must fall back to unblended cost"

        # And the discount must be zero, not 100%.
        assert ratecard.effective_discount(store) == 0.0


def test_populated_net_columns_are_still_used(tmp_path):
    """The fallback must not fire when the discount is real."""
    import duckdb

    path = tmp_path / "with-edp.parquet"
    con = duckdb.connect()
    con.execute(
        f"""
        COPY (SELECT
            '2026-08-01T00:00:00Z' AS "bill_billing_period_start_date",
            'Usage'                AS "line_item_line_item_type",
            'AmazonEC2'            AS "line_item_product_code",
            'BoxUsage:m5.large'    AS "line_item_usage_type",
            'i-0abc'               AS "line_item_resource_id",
            100.0                  AS "line_item_usage_amount",
            100.0                  AS "line_item_unblended_cost",
            84.0                   AS "line_item_net_unblended_cost"
        ) TO '{path}' (FORMAT PARQUET)
        """
    )
    con.close()

    with Store() as store:
        ingested = cur.ingest(store, str(path))
        assert ingested.schema.has_net_columns
        assert store.scalar(
            f"SELECT SUM(billed_cost) FROM {cur.LINES}"
        ) == pytest.approx(84.0)
        assert ratecard.effective_discount(store) == pytest.approx(0.16)


# --- an in-flight month cannot be reconciled (found on a real account) ---


def _period_bill(tmp_path, name, rows):
    """rows: (usage_start, cost)."""
    import duckdb

    path = tmp_path / name
    con = duckdb.connect()
    con.execute(
        'CREATE TABLE t("bill_billing_period_start_date" VARCHAR, '
        '"line_item_line_item_type" VARCHAR, "line_item_product_code" VARCHAR, '
        '"line_item_usage_type" VARCHAR, "line_item_resource_id" VARCHAR, '
        '"line_item_usage_amount" DOUBLE, "line_item_unblended_cost" DOUBLE, '
        '"line_item_usage_start_date" VARCHAR)'
    )
    con.executemany(
        "INSERT INTO t VALUES (?,'Usage','AmazonEC2','BoxUsage:m5.large','i-0abc',1.0,?,?)",
        [(f"{stamp[:7]}-01T00:00:00Z", cost, stamp) for stamp, cost in rows],
    )
    con.execute(f"COPY (SELECT * FROM t) TO '{path}' (FORMAT PARQUET)")
    con.close()
    return path


def test_month_still_running_is_not_reconciled(tmp_path):
    """The CUR and Cost Explorer are separate AWS pipelines that refresh at
    different times. On a real account the CUR was one day ahead, producing a
    5.71% "mismatch" that was purely freshness. The gate is for catching our
    arithmetic, not AWS's asynchrony.
    """
    path = _period_bill(
        tmp_path, "partial.parquet",
        [(f"2026-08-{d:02d}T00:00:00Z", 5.0) for d in range(1, 8)],   # 7 of 31
    )
    with Store() as store:
        cur.ingest(store, str(path))
        result = reconcile.reconcile(store, expected_totals={"2026-08": 30.0})

    assert result.verdict is reconcile.Verdict.IN_PROGRESS
    assert not result.figures_are_trustworthy
    assert result.failures == [], "an in-flight month must not be a failure"


def test_a_closed_month_is_still_reconciled(tmp_path):
    """The skip must not swallow genuine mismatches on finished months."""
    path = _period_bill(
        tmp_path, "closed.parquet",
        [(f"2026-06-{d:02d}T00:00:00Z", 5.0) for d in range(1, 31)],  # all of June
    )
    with Store() as store:
        cur.ingest(store, str(path))

        assert reconcile.reconcile(
            store, expected_totals={"2026-06": 150.0}
        ).verdict is reconcile.Verdict.PASS

        wrong = reconcile.reconcile(store, expected_totals={"2026-06": 300.0})
        assert wrong.verdict is reconcile.Verdict.FAIL
        assert wrong.failures
