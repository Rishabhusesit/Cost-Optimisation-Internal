"""CUR ingest: point DuckDB at the report and normalise it.

The CUR is never copied into our own storage. DuckDB reads the parquet/csv
where it already lives (local path or s3://) and we build a view over it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from cloudlens import schema
from cloudlens.schema import CurSchema
from cloudlens.store import Store

RAW = "cur_raw"
LINES = "cur_lines"


@dataclass(frozen=True)
class Ingested:
    schema: CurSchema
    row_count: int
    billing_periods: list[str]
    source: str


def _scan_expr(source: str) -> str:
    """DuckDB read function for a CUR location.

    Handles a single file, a glob, or a directory of hive-partitioned exports.
    """
    s = str(source)
    lowered = s.lower()

    if any(ch in s for ch in "*?[") or lowered.endswith((".parquet", ".csv", ".csv.gz")):
        pattern = s
    else:
        # A directory: CUR exports are partitioned, so recurse.
        pattern = s.rstrip("/") + "/**/*"
        if not lowered.startswith("s3://") and Path(s).is_dir():
            if any(Path(s).rglob("*.parquet")):
                pattern += ".parquet"
            elif any(Path(s).rglob("*.csv.gz")):
                pattern += ".csv.gz"
            elif any(Path(s).rglob("*.csv")):
                pattern += ".csv"
            else:
                raise FileNotFoundError(f"No .parquet or .csv files found under {s}")
        else:
            pattern += ".parquet"

    if pattern.lower().endswith(".parquet") or ".parquet" in pattern.lower():
        return f"read_parquet('{pattern}', union_by_name=true, filename=true)"
    return (
        f"read_csv('{pattern}', union_by_name=true, filename=true, "
        "header=true, sample_size=-1, all_varchar=true)"
    )


def ingest(store: Store, source: str, *, s3_region: str | None = None) -> Ingested:
    """Register the CUR and build the normalised `cur_lines` view."""
    if str(source).lower().startswith("s3://"):
        store.sql("INSTALL httpfs; LOAD httpfs;")
        store.sql("SET s3_region = ?;", [s3_region or "us-east-1"])
        # Picks up the standard AWS credential chain already on the machine.
        store.sql("SET s3_use_ssl = true;")
        try:
            store.sql("CALL load_aws_credentials();")
        except Exception:
            # Older duckdb, or no profile configured — env vars may still work.
            pass

    store.sql(f"CREATE OR REPLACE VIEW {RAW} AS SELECT * FROM {_scan_expr(source)}")

    cols = store.columns(RAW)
    cur_schema = schema.detect(cols)
    _build_lines_view(store, cur_schema)

    row_count = store.scalar(f"SELECT COUNT(*) FROM {LINES}") or 0
    periods = [
        r[0]
        for r in store.rows(
            f"SELECT DISTINCT billing_period FROM {LINES} "
            "WHERE billing_period IS NOT NULL ORDER BY 1"
        )
    ]
    return Ingested(
        schema=cur_schema,
        row_count=row_count,
        billing_periods=periods,
        source=str(source),
    )


def _build_lines_view(store: Store, s: CurSchema) -> None:
    """Normalise the CUR into canonical column names + derived cost measures."""

    def text(canonical: str) -> str:
        c = s.col(canonical)
        return f"CAST({c} AS VARCHAR)" if c else "NULL"

    def period() -> str:
        c = s.col("billing_period")
        if not c:
            return "NULL"
        # Billing period is a timestamp in some exports, a string in others.
        return f"strftime(TRY_CAST({c} AS TIMESTAMP), '%Y-%m')"

    # Tag columns are per-account, so they are projected into the view under
    # their normalised keys ("tag:owner"). Downstream code never needs to know
    # which dialect named them.
    tag_selects = "".join(
        f',\n            NULLIF(CAST("{column}" AS VARCHAR), \'\') AS "tag:{key}"'
        for key, column in sorted(s.tag_columns.items())
    )

    select = f"""
        CREATE OR REPLACE VIEW {LINES} AS
        SELECT
            {period()}                          AS billing_period,
            {text('payer_account_id')}          AS payer_account_id,
            {text('usage_account_id')}          AS usage_account_id,
            {text('invoice_id')}                AS invoice_id,
            {text('line_item_type')}            AS line_item_type,
            {text('product_code')}              AS product_code,
            {text('usage_type')}                AS usage_type,
            {text('operation')}                 AS operation,
            {text('resource_id')}               AS resource_id,
            {text('region')}                    AS region,
            {text('instance_type')}             AS instance_type,
            {text('purchase_option')}           AS purchase_option,
            TRY_CAST({s.col('usage_start') or 'NULL'} AS TIMESTAMP) AS usage_start,
            {s.num('usage_amount')}             AS usage_amount,
            {s.num('unblended_cost')}           AS unblended_cost,
            {schema.invoice_total_expr(s)}      AS billed_cost,
            {schema.net_amortized_expr(s)}      AS net_amortized_cost{tag_selects}
        FROM {RAW}
    """
    store.sql(select)
