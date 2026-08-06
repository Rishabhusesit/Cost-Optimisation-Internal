"""Cost Explorer ingest — the no-setup path.

The billing export is the better source, but it does not exist until AWS writes
one, which takes a day on an account that has never had it enabled. Cost
Explorer needs nothing switched on and answers immediately, so this exists to
make the first run possible on any account, today.

It is genuinely weaker and says so everywhere. Cost Explorer returns aggregates,
not line items, which removes three things:

  no resource ids   -> no attribution, no per-resource findings, no code join
  no hourly detail  -> no usage-shape or schedulable analysis
  no invoice tie    -> reconciling Cost Explorer against itself proves nothing

What it does keep is the thing that matters most: `NetAmortizedCost` and
`NetUnblendedCost` are real metrics, so the effective rate card and the observed
enterprise discount are still derived from what this account actually pays
rather than from a public price list.

Each request costs $0.01, so the number of calls is bounded and reported.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from cloudlens.ingest.cur import LINES
from cloudlens.schema import CurSchema, Dialect
from cloudlens.store import Store

# Two is the maximum Cost Explorer allows.
GROUP_BY = ("SERVICE", "USAGE_TYPE")

METRICS = ("UnblendedCost", "NetUnblendedCost", "NetAmortizedCost", "UsageQuantity")

COST_PER_REQUEST = 0.01


@dataclass(frozen=True)
class Ingested:
    schema: CurSchema
    row_count: int
    billing_periods: list[str]
    source: str
    requests: int

    @property
    def api_cost(self) -> float:
        return self.requests * COST_PER_REQUEST

    @property
    def limitations(self) -> list[str]:
        return [
            "No resource IDs: Cost Explorer returns aggregates, so ownership, "
            "per-resource findings and the code join are unavailable.",
            "No hourly detail: usage-shape and schedulable analysis need an "
            "hourly bill.",
            "No independent invoice: reconciling Cost Explorer against itself "
            "would prove nothing, so the reconciliation gate does not run.",
        ]


def ingest(
    store: Store,
    *,
    profile: str | None = None,
    months: int = 3,
    granularity: str = "DAILY",
    region: str = "us-east-1",
) -> Ingested:
    """Pull Cost Explorer into the same `cur_lines` shape everything else reads."""
    import boto3

    session = boto3.Session(profile_name=profile) if profile else boto3.Session()
    client = session.client("ce", region_name=region)

    end = date.today()
    start = (end - timedelta(days=31 * months)).replace(day=1)

    rows: list[tuple] = []
    requests = 0
    token = None

    while True:
        kwargs = {
            "TimePeriod": {"Start": start.isoformat(), "End": end.isoformat()},
            "Granularity": granularity,
            "Metrics": list(METRICS),
            "GroupBy": [{"Type": "DIMENSION", "Key": key} for key in GROUP_BY],
        }
        if token:
            kwargs["NextPageToken"] = token

        response = client.get_cost_and_usage(**kwargs)
        requests += 1

        for period in response["ResultsByTime"]:
            day = period["TimePeriod"]["Start"]
            for group in period.get("Groups", []):
                service, usage_type = (group["Keys"] + ["", ""])[:2]
                metrics = group["Metrics"]
                rows.append(
                    (
                        day[:7],                       # billing period
                        day,                           # usage start
                        service,
                        usage_type,
                        _amount(metrics, "UsageQuantity"),
                        _amount(metrics, "UnblendedCost"),
                        _amount(metrics, "NetUnblendedCost"),
                        _amount(metrics, "NetAmortizedCost"),
                    )
                )

        token = response.get("NextPageToken")
        if not token:
            break

    _build_view(store, rows)

    periods = sorted({row[0] for row in rows})
    return Ingested(
        # Cost Explorer is neither dialect; it is reported as v2 because the
        # canonical column names downstream are the same either way.
        schema=CurSchema(dialect=Dialect.V2, present={}, tag_columns={}),
        row_count=len(rows),
        billing_periods=periods,
        source="cost-explorer",
        requests=requests,
    )


def _amount(metrics: dict, key: str) -> float:
    try:
        return float(metrics[key]["Amount"])
    except (KeyError, TypeError, ValueError):
        return 0.0


def _build_view(store: Store, rows: list[tuple]) -> None:
    """Materialise Cost Explorer results as `cur_lines`.

    Columns absent from Cost Explorer are present but NULL rather than missing,
    so every downstream query still parses. A rule that needs resource_id finds
    nothing, which is the correct outcome — better than failing to run.
    """
    store.sql("DROP TABLE IF EXISTS ce_rows")
    store.sql(
        """
        CREATE TABLE ce_rows (
            billing_period      VARCHAR,
            usage_start_text    VARCHAR,
            product_code        VARCHAR,
            usage_type          VARCHAR,
            usage_amount        DOUBLE,
            unblended_cost      DOUBLE,
            net_unblended_cost  DOUBLE,
            net_amortized       DOUBLE
        )
        """
    )
    if rows:
        store.con.executemany(
            "INSERT INTO ce_rows VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows
        )

    store.sql(
        f"""
        CREATE OR REPLACE VIEW {LINES} AS
        SELECT
            billing_period,
            NULL                              AS payer_account_id,
            NULL                              AS usage_account_id,
            NULL                              AS invoice_id,
            'Usage'                           AS line_item_type,
            product_code,
            usage_type,
            NULL                              AS operation,
            NULL                              AS resource_id,
            NULL                              AS region,
            NULL                              AS instance_type,
            NULL                              AS purchase_option,
            TRY_CAST(usage_start_text AS TIMESTAMP) AS usage_start,
            usage_amount,
            unblended_cost,
            net_unblended_cost                AS billed_cost,
            net_amortized                     AS net_amortized_cost
        FROM ce_rows
        """
    )
