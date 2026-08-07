"""The reconciliation gate.

The hardest rule in the product: if our computed total does not tie to what AWS
actually billed, we publish the discrepancy — not the savings numbers.

No competitor does this. It converts "trust our dashboard" into "here is the
arithmetic, and it ties out." When the gate fails, every downstream dollar
figure is marked unverified rather than quietly shipped.

Note the measure: reconciliation uses *unblended* cost, because that is what
appeared on the invoice for that month. Amortized cost redistributes commitment
charges across the commitment term, so it deliberately will not tie to a single
month's bill — which is exactly why it must not be used here.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from enum import Enum

from cloudlens.ingest.cur import LINES
from cloudlens.store import Store

# Real CURs carry credits, refunds, tax and marketplace charges. A gate with no
# tolerance blocks every run; too loose and the guarantee is meaningless.
DEFAULT_TOLERANCE = 0.005  # 0.5%


class Verdict(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    NO_REFERENCE = "no_reference"   # nothing to reconcile against
    IN_PROGRESS = "in_progress"     # the month is still running


@dataclass(frozen=True)
class PeriodResult:
    billing_period: str
    computed: float
    expected: float | None
    charge_type_breakdown: dict[str, float] = field(default_factory=dict)
    complete: bool = True

    @property
    def delta(self) -> float | None:
        if self.expected is None:
            return None
        return self.computed - self.expected

    @property
    def delta_fraction(self) -> float | None:
        if self.expected is None or self.expected == 0:
            return None
        return (self.computed - self.expected) / abs(self.expected)

    def verdict(self, tolerance: float) -> Verdict:
        # A month still in progress cannot be reconciled. The CUR and Cost
        # Explorer are separate AWS pipelines that refresh at different times,
        # so an in-flight period differs between them by however many hours
        # apart they happen to be — on a real account that was 5.71%, entirely
        # from the CUR being one day ahead. The gate exists to catch mistakes
        # in our arithmetic, not to rediscover that AWS updates asynchronously.
        if not self.complete:
            return Verdict.IN_PROGRESS
        if self.expected is None:
            return Verdict.NO_REFERENCE
        frac = self.delta_fraction
        if frac is None:
            return Verdict.NO_REFERENCE
        return Verdict.PASS if abs(frac) <= tolerance else Verdict.FAIL


@dataclass(frozen=True)
class Reconciliation:
    periods: list[PeriodResult]
    tolerance: float

    @property
    def verdict(self) -> Verdict:
        """The strongest thing we can honestly say about the whole run.

        A real failure outranks everything. Otherwise a single reconciled
        period is enough to vouch for the arithmetic. Only if nothing could be
        checked does the reason matter — and "the month is still running" is a
        different situation from "you gave us nothing to check against".
        """
        verdicts = [p.verdict(self.tolerance) for p in self.periods]
        if any(v is Verdict.FAIL for v in verdicts):
            return Verdict.FAIL
        if any(v is Verdict.PASS for v in verdicts):
            return Verdict.PASS
        if verdicts and all(v is Verdict.IN_PROGRESS for v in verdicts):
            return Verdict.IN_PROGRESS
        return Verdict.NO_REFERENCE

    @property
    def figures_are_trustworthy(self) -> bool:
        """Whether downstream dollar figures may be published unqualified."""
        return self.verdict is Verdict.PASS

    @property
    def failures(self) -> list[PeriodResult]:
        return [p for p in self.periods if p.verdict(self.tolerance) is Verdict.FAIL]


def _is_complete(period: str, last_seen) -> bool:
    """Whether the bill covers the whole month, judged from the data."""
    if last_seen is None:
        return False
    try:
        year, month = (int(part) for part in period.split("-")[:2])
    except (ValueError, TypeError):
        return False
    return getattr(last_seen, "day", 0) >= calendar.monthrange(year, month)[1]


def reconcile(
    store: Store,
    *,
    expected_totals: dict[str, float] | None = None,
    tolerance: float = DEFAULT_TOLERANCE,
) -> Reconciliation:
    """Compare computed spend to the invoice, per billing period.

    `expected_totals` maps billing period ("2026-07") to the invoice total. When
    absent we cannot reconcile — and we say so, rather than assuming we're right.
    """
    expected_totals = expected_totals or {}

    rows = store.rows(
        f"""
        SELECT billing_period, SUM(billed_cost) AS computed, MAX(usage_start)
        FROM {LINES}
        WHERE billing_period IS NOT NULL
        GROUP BY 1
        ORDER BY 1
        """
    )

    periods = []
    for billing_period, computed, last_seen in rows:
        breakdown = {
            line_item_type or "(none)": total
            for line_item_type, total in store.rows(
                f"""
                SELECT line_item_type, SUM(billed_cost)
                FROM {LINES}
                WHERE billing_period = ?
                GROUP BY 1
                ORDER BY 2 DESC
                """,
                [billing_period],
            )
        }
        periods.append(
            PeriodResult(
                billing_period=billing_period,
                computed=computed or 0.0,
                expected=expected_totals.get(billing_period),
                charge_type_breakdown=breakdown,
                complete=_is_complete(billing_period, last_seen),
            )
        )

    return Reconciliation(periods=periods, tolerance=tolerance)
