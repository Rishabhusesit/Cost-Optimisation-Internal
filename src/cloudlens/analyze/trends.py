"""Trends, movers and spikes — the questions asked before any finding.

Findings answer "what should I fix". These answer "what changed and why", which
is what someone actually asks first when a bill goes up, and what a first
engagement can deliver before anyone has agreed to hand over source code.

All of it comes from the bill: an hourly CUR is a time series per resource, so
growth, spikes and new arrivals are arithmetic rather than inference. Nothing
here needs Cost Anomaly Detection to be enabled, and nothing here is a forecast.
"""

from __future__ import annotations

from dataclasses import dataclass

from cloudlens.ingest.cur import LINES
from cloudlens.store import Store

# A day must exceed the trailing mean by this many standard deviations *and* by
# a real amount of money before it is worth calling a spike. Statistics alone
# will flag a $3 wobble on a quiet service and bury the reader in noise.
SPIKE_SIGMA = 3.0
SPIKE_MIN_DELTA = 50.0
SPIKE_WINDOW_DAYS = 14

# A perfectly steady service has zero standard deviation, so a pure sigma test
# can never flag it — and a flat line that suddenly jumps is the most obvious
# spike there is. The deviation is floored at a fraction of the baseline so a
# steady $20/day service still gets a sensible band.
SPIKE_DEVIATION_FLOOR = 0.10


@dataclass(frozen=True)
class Mover:
    dimension: str          # e.g. "AmazonRDS" or "BoxUsage:m5.xlarge"
    previous: float
    current: float

    @property
    def delta(self) -> float:
        return self.current - self.previous

    @property
    def growth(self) -> float | None:
        return self.delta / self.previous if self.previous else None

    def describe(self) -> str:
        if self.previous == 0:
            return f"{self.dimension}: new, ${self.current:,.2f}"
        return (
            f"{self.dimension}: ${self.previous:,.2f} → ${self.current:,.2f} "
            f"({self.growth * 100:+.1f}%)"
        )


@dataclass(frozen=True)
class Spike:
    day: str
    dimension: str
    amount: float
    baseline: float

    @property
    def delta(self) -> float:
        return self.amount - self.baseline

    def describe(self) -> str:
        return (
            f"{self.day}: {self.dimension} cost ${self.amount:,.2f} against a "
            f"{SPIKE_WINDOW_DAYS}-day average of ${self.baseline:,.2f} "
            f"(+${self.delta:,.2f})"
        )


def monthly_totals(store: Store) -> list[tuple[str, float]]:
    return [
        (period, total or 0.0)
        for period, total in store.rows(
            f"""
            SELECT billing_period, SUM(net_amortized_cost)
            FROM {LINES}
            WHERE billing_period IS NOT NULL
            GROUP BY 1 ORDER BY 1
            """
        )
    ]


def movers(
    store: Store, *, by: str = "product_code", limit: int = 10, min_delta: float = 1.0
) -> list[Mover]:
    """What drove the change between the two most recent periods.

    A total that went up by 8% is not actionable. The service and usage type
    that caused it is.
    """
    if by not in ("product_code", "usage_type", "usage_account_id", "region"):
        raise ValueError(f"Cannot group by {by!r}.")

    periods = [p for p, _ in monthly_totals(store)]
    if len(periods) < 2:
        return []
    previous, current = periods[-2], periods[-1]

    rows = store.rows(
        f"""
        SELECT
            COALESCE(NULLIF({by}, ''), '(unattributed)') AS dimension,
            SUM(CASE WHEN billing_period = ? THEN net_amortized_cost ELSE 0 END),
            SUM(CASE WHEN billing_period = ? THEN net_amortized_cost ELSE 0 END)
        FROM {LINES}
        WHERE billing_period IN (?, ?)
        GROUP BY 1
        """,
        [previous, current, previous, current],
    )

    found = [
        Mover(dimension=dimension, previous=before or 0.0, current=after or 0.0)
        for dimension, before, after in rows
    ]
    found = [m for m in found if abs(m.delta) >= min_delta]
    return sorted(found, key=lambda m: abs(m.delta), reverse=True)[:limit]


def spikes(
    store: Store,
    *,
    by: str = "product_code",
    sigma: float = SPIKE_SIGMA,
    min_delta: float = SPIKE_MIN_DELTA,
) -> list[Spike]:
    """Days that broke their own trailing pattern.

    Compared against each dimension's own recent history rather than a global
    threshold, so a service that normally costs $10/day and jumps to $400 is
    caught even while a service that always costs $5,000/day is not.
    """
    if by not in ("product_code", "usage_type", "usage_account_id"):
        raise ValueError(f"Cannot group by {by!r}.")

    rows = store.rows(
        f"""
        WITH daily AS (
            SELECT
                CAST(date_trunc('day', usage_start) AS DATE)  AS day,
                COALESCE(NULLIF({by}, ''), '(unattributed)')  AS dimension,
                SUM(net_amortized_cost)                       AS amount
            FROM {LINES}
            WHERE usage_start IS NOT NULL
            GROUP BY 1, 2
        ),
        stats AS (
            SELECT
                day, dimension, amount,
                AVG(amount) OVER w                      AS baseline,
                COALESCE(STDDEV(amount) OVER w, 0)       AS deviation,
                COUNT(*)    OVER w                      AS history
            FROM daily
            WINDOW w AS (
                PARTITION BY dimension ORDER BY day
                ROWS BETWEEN {SPIKE_WINDOW_DAYS} PRECEDING AND 1 PRECEDING
            )
        )
        SELECT day, dimension, amount, baseline
        FROM stats
        WHERE history >= 7
          AND baseline > 0
          AND amount - baseline >= {min_delta}
          AND amount > baseline
              + {sigma} * GREATEST(deviation, baseline * {SPIKE_DEVIATION_FLOOR})
        ORDER BY amount - baseline DESC
        """
    )
    return [
        Spike(day=str(day), dimension=dimension, amount=amount or 0.0, baseline=baseline or 0.0)
        for day, dimension, amount, baseline in rows
    ]


def new_resources(store: Store, *, limit: int = 15, min_cost: float = 1.0):
    """Resources that first appeared in the latest period, and their run rate.

    Useful on a first engagement: it shows what the account started paying for
    recently, which is usually what someone is about to be asked about.
    """
    periods = [p for p, _ in monthly_totals(store)]
    if len(periods) < 2:
        return []
    latest = periods[-1]

    return store.rows(
        f"""
        SELECT resource_id,
               MAX(product_code)       AS product_code,
               SUM(net_amortized_cost) AS cost,
               MIN(usage_start)        AS first_seen
        FROM {LINES}
        WHERE resource_id IS NOT NULL AND resource_id <> ''
          AND billing_period = ?
          AND resource_id NOT IN (
              SELECT DISTINCT resource_id FROM {LINES}
              WHERE billing_period < ? AND resource_id IS NOT NULL
          )
        GROUP BY resource_id
        HAVING SUM(net_amortized_cost) >= {min_cost}
        ORDER BY cost DESC
        LIMIT {int(limit)}
        """,
        [latest, latest],
    )
