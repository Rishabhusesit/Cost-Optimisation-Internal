"""Tests for CUR source resolution and discount derivation.

Both cover bugs found by reading the code rather than by a failing test, so the
tests exist to stop them coming back.
"""

from __future__ import annotations

import pytest

from cloudlens.fixtures import synth
from cloudlens.ingest import cur
from cloudlens.ingest.cur import LINES, _resolve_source
from cloudlens.model import ratecard
from cloudlens.store import Store


# --- format detection -------------------------------------------------


def test_explicit_extensions_win(tmp_path):
    assert _resolve_source("exports/cur.parquet")[1] == "parquet"
    assert _resolve_source("exports/cur.csv")[1] == "csv"
    assert _resolve_source("exports/cur.csv.gz")[1] == "csv"


def test_directory_name_never_decides_the_format(tmp_path):
    """A CSV under a directory called 'parquet-exports' is still a CSV.

    The original implementation searched for '.parquet' anywhere in the path,
    which read this file with the wrong reader.
    """
    misleading = tmp_path / "parquet-exports"
    misleading.mkdir()
    (misleading / "cur.csv").write_text("a,b\n1,2\n")

    pattern, fmt = _resolve_source(str(misleading))
    assert fmt == "csv"
    assert pattern.endswith(".csv")


def test_directory_prefers_parquet_when_both_exist(tmp_path):
    (tmp_path / "cur.csv").write_text("a,b\n1,2\n")
    (tmp_path / "cur.parquet").write_bytes(b"PAR1")

    assert _resolve_source(str(tmp_path))[1] == "parquet"


def test_extensionless_file_is_sniffed(tmp_path):
    parquet = tmp_path / "export-0001"
    parquet.write_bytes(b"PAR1" + b"\x00" * 32)
    assert _resolve_source(str(parquet))[1] == "parquet"

    csv = tmp_path / "export-0002"
    csv.write_text("a,b\n1,2\n")
    assert _resolve_source(str(csv))[1] == "csv"


def test_s3_prefix_defaults_to_parquet():
    pattern, fmt = _resolve_source("s3://billing-bucket/cur/exports")
    assert fmt == "parquet"
    assert pattern == "s3://billing-bucket/cur/exports/**/*.parquet"


def test_ambiguous_glob_is_refused_not_guessed(tmp_path):
    with pytest.raises(ValueError, match="Cannot tell the file format"):
        _resolve_source(str(tmp_path / "exports" / "*"))


def test_missing_source_is_reported_clearly(tmp_path):
    with pytest.raises(FileNotFoundError):
        _resolve_source(str(tmp_path / "nope.parquet").replace(".parquet", ""))


def test_empty_directory_is_reported_clearly(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(FileNotFoundError, match="No .parquet or .csv"):
        _resolve_source(str(empty))


def test_paths_with_quotes_do_not_break_sql(tmp_path):
    """A quote in a path must not terminate the SQL string literal."""
    awkward = tmp_path / "it's-billing"
    awkward.mkdir()
    (awkward / "cur.parquet").write_bytes(b"PAR1")

    expr = cur._scan_expr(str(awkward))
    assert "it''s-billing" in expr


# --- discount derivation ----------------------------------------------


@pytest.fixture
def store_with_cur(tmp_path):
    path, truth = synth.generate(tmp_path)
    with Store() as store:
        cur.ingest(store, str(path))
        yield store, truth


def test_discount_excludes_credits_and_tax(store_with_cur):
    """Credits reduce the bill but are not a negotiated *rate*.

    Including them inflates the discount, which then inflates every finding we
    price against it — error in exactly the direction we exist to avoid.
    """
    store, truth = store_with_cur

    usage_only = ratecard.effective_discount(store)
    assert usage_only == pytest.approx(truth.edp_discount, rel=1e-9)

    gross, net = store.one(f"SELECT SUM(unblended_cost), SUM(billed_cost) FROM {LINES}")
    all_rows = 1 - net / gross
    assert all_rows > usage_only  # the old, wrong figure


def test_no_net_columns_means_no_discount(tmp_path):
    """An account with no EDP pays list price, and we must say so."""
    import duckdb

    path = tmp_path / "no-net.parquet"
    con = duckdb.connect()
    con.execute(
        f"""
        COPY (SELECT
            '2026-07-01T00:00:00Z' AS "bill_billing_period_start_date",
            'Usage'                AS "line_item_line_item_type",
            'AmazonEC2'            AS "line_item_product_code",
            'BoxUsage:m5.large'    AS "line_item_usage_type",
            'i-0test'              AS "line_item_resource_id",
            100.0                  AS "line_item_usage_amount",
            9.6                    AS "line_item_unblended_cost"
        ) TO '{path}' (FORMAT PARQUET)
        """
    )
    con.close()

    with Store() as store:
        ingested = cur.ingest(store, str(path))
        assert not ingested.schema.has_net_columns
        assert ratecard.effective_discount(store) == 0.0

        # Rates fall back to gross cost rather than silently reporting zero.
        card = ratecard.derive(store)
        rate = card.lookup("AmazonEC2", "BoxUsage:m5.large")
        assert rate.effective_rate == pytest.approx(0.096)
