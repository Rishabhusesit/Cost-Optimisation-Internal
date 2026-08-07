"""CUR ingest: point DuckDB at the report and normalise it.

The CUR is never copied into our own storage. DuckDB reads the parquet/csv
where it already lives (local path or s3://) and we build a view over it.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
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


_PARQUET_SUFFIXES = (".parquet", ".pq")
_CSV_SUFFIXES = (".csv", ".csv.gz", ".csv.zst", ".gz")


def _resolve_source(source: str) -> tuple[str, str]:
    """Work out the glob pattern and file format for a CUR location.

    Format is decided from the *file extension being matched*, never by looking
    for a substring in the path: a CSV export living under a directory called
    "parquet-exports" must still be read as CSV.
    """
    s = str(source)
    lowered = s.lower()
    is_remote = lowered.startswith("s3://")
    has_glob = any(ch in s for ch in "*?[")

    # An explicit file or glob: trust the extension it ends with. A bare glob
    # such as "exports/*" has none, so it falls through to probing below.
    if lowered.endswith(_PARQUET_SUFFIXES):
        return s, "parquet"
    if lowered.endswith(_CSV_SUFFIXES):
        return s, "csv"
    if has_glob:
        raise ValueError(
            f"Cannot tell the file format from {s!r} — end the pattern with "
            "an extension, e.g. '*.parquet' or '*.csv.gz'."
        )

    base = s.rstrip("/")

    # Remote prefixes cannot be probed cheaply; CUR exports default to parquet.
    if is_remote:
        return f"{base}/**/*.parquet", "parquet"

    path = Path(s)
    if path.is_dir():
        for suffixes, fmt in ((_PARQUET_SUFFIXES, "parquet"), (_CSV_SUFFIXES, "csv")):
            for suffix in suffixes:
                if next(path.rglob(f"*{suffix}"), None) is not None:
                    return f"{base}/**/*{suffix}", fmt
        raise FileNotFoundError(f"No .parquet or .csv files found under {s}")

    if not path.exists():
        raise FileNotFoundError(f"CUR source not found: {s}")

    # An extensionless file: peek at the parquet magic bytes.
    try:
        with path.open("rb") as handle:
            magic = handle.read(4)
    except OSError:
        magic = b""
    return s, "parquet" if magic == b"PAR1" else "csv"


def _scan_expr(source: str) -> str:
    """DuckDB read function for a CUR location."""
    pattern, fmt = _resolve_source(source)
    quoted = pattern.replace("'", "''")

    if fmt == "parquet":
        return f"read_parquet('{quoted}', union_by_name=true, filename=true)"
    return (
        f"read_csv('{quoted}', union_by_name=true, filename=true, "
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
    cur_schema = _drop_empty_columns(store, cur_schema)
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


# Columns whose mere presence changes how every downstream figure is computed.
# AWS emits net_* and commitment columns on every CUR, populated or not: an
# account with no enterprise discount gets `line_item_net_unblended_cost` as a
# column of 6,644 NULLs. Treating "declared" as "usable" made a real bill total
# $0.00 and report a 100% discount.
_MUST_HAVE_VALUES = (
    "net_unblended_cost",
    "sp_net_effective_cost",
    "ri_net_effective_cost",
    "sp_effective_cost",
    "ri_effective_cost",
)


def _drop_empty_columns(store: Store, s: CurSchema) -> CurSchema:
    """Forget columns that exist but carry no data anywhere.

    Presence is not usability. A column of NULLs is indistinguishable from an
    absent one for every purpose we have, and pretending otherwise silently
    zeroes the bill.
    """
    present = dict(s.present)

    for canonical in _MUST_HAVE_VALUES:
        column = s.present.get(canonical)
        if not column:
            continue
        populated = store.scalar(
            f'SELECT COUNT("{column}") FROM {RAW}'
        )
        if not populated:
            del present[canonical]

    if present == s.present:
        return s
    return replace(s, present=present)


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
