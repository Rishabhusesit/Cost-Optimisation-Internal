"""Trends, movers and spikes — the questions asked before any finding.

Findings answer "what should I fix". These answer "what changed and why", which
is what someone actually asks first when a bill goes up, and what a first
engagement can deliver before anyone has agreed to hand over source code.

All of it comes from the bill: an hourly CUR is a time series per resource, so
growth, spikes and new arrivals are arithmetic rather than inference. Nothing
here needs Cost Anomaly Detection to be enabled, and nothing here is a forecast.
"""

from __future__ import annotations

import calendar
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
        for period, total, _ in period_summary(store)
    ]


def period_summary(store: Store) -> list[tuple[str, float, bool]]:
    """(period, total, complete). A period is incomplete if it is still running.

    This matters more than it sounds. The current month is always partial, so
    comparing it against a full one shows every service down 80-90% — which is
    the calendar, not the bill. A first report full of alarming false declines
    is how a tool loses its reader on page one.
    """
    rows = store.rows(
        f"""
        SELECT billing_period,
               SUM(net_amortized_cost)  AS total,
               MAX(usage_start)         AS last_seen
        FROM {LINES}
        WHERE billing_period IS NOT NULL
        GROUP BY 1 ORDER BY 1
        """
    )

    out = []
    for period, total, last_seen in rows:
        out.append((period, total or 0.0, _is_complete(period, last_seen)))
    return out


def _is_complete(period: str, last_seen) -> bool:
    """Whether the bill covers the whole month.

    Judged from the data rather than the clock: the last hour we have billed
    must fall on the month's final day. A period whose data stops early is
    incomplete whether that is because the month is still running or because
    the export was cut short.
    """
    if last_seen is None:
        return False
    try:
        year, month = (int(part) for part in period.split("-")[:2])
    except (ValueError, TypeError):
        return False

    last_day = calendar.monthrange(year, month)[1]
    return getattr(last_seen, "day", 0) >= last_day


def movers(
    store: Store, *, by: str = "product_code", limit: int = 10, min_delta: float = 1.0
) -> list[Mover]:
    """What drove the change between the two most recent periods.

    A total that went up by 8% is not actionable. The service and usage type
    that caused it is.
    """
    if by not in ("product_code", "usage_type", "usage_account_id", "region"):
        raise ValueError(f"Cannot group by {by!r}.")

    # Complete periods only. A partial month compared against a full one is
    # not a trend, and reporting it as one is worse than reporting nothing.
    periods = [p for p, _, complete in period_summary(store) if complete]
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
    periods = [p for p, _, complete in period_summary(store) if complete]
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


def current_run_rate(store: Store) -> float | None:
    """What the latest period is on course to cost for a full month.

    The trailing average answers "what has this account been costing". A
    saving answers "what stops being spent from here". Those are the same
    number only on an account whose spend is flat, and a bill that just
    acquired a new charge is exactly the case where they are not.

    Extrapolated from the days actually observed in the newest period, so a
    month three days in is scaled by its own daily rate rather than assumed to
    be nearly over.
    """
    rows = store.rows(
        f"""
        SELECT SUM(net_amortized_cost), COUNT(DISTINCT usage_start)
        FROM {LINES}
        WHERE billing_period = (SELECT MAX(billing_period) FROM {LINES})
        """
    )
    if not rows:
        return None

    cost, days = rows[0]
    if not cost or not days or days <= 0:
        return None
    return float(cost) / float(days) * 30.4
