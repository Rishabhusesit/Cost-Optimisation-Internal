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
    NO_REFERENCE = "no_reference"  # nothing to reconcile against


@dataclass(frozen=True)
class PeriodResult:
    billing_period: str
    computed: float
    expected: float | None
    charge_type_breakdown: dict[str, float] = field(default_factory=dict)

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
        verdicts = [p.verdict(self.tolerance) for p in self.periods]
        if any(v is Verdict.FAIL for v in verdicts):
            return Verdict.FAIL
        if any(v is Verdict.PASS for v in verdicts):
            return Verdict.PASS
        return Verdict.NO_REFERENCE

    @property
    def figures_are_trustworthy(self) -> bool:
        """Whether downstream dollar figures may be published unqualified."""
        return self.verdict is Verdict.PASS

    @property
    def failures(self) -> list[PeriodResult]:
        return [p for p in self.periods if p.verdict(self.tolerance) is Verdict.FAIL]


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
        SELECT billing_period, SUM(billed_cost) AS computed
        FROM {LINES}
        WHERE billing_period IS NOT NULL
        GROUP BY 1
        ORDER BY 1
        """
    )

    periods = []
    for billing_period, computed in rows:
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
            )
        )

    return Reconciliation(periods=periods, tolerance=tolerance)


def self_consistency(store: Store) -> dict[str, float]:
    """Internal check that the amortization formula does not double-count.

    Over a full billing period the amortized total should be close to the
    unblended total: amortization moves commitment cost *within* the term, so a
    large gap on a single month is expected, but a gap of the same size as the
    Savings Plan spend usually means covered usage has been counted twice.

    Returns the ratio per period for display; interpretation is the caller's.
    """
    rows = store.rows(
        f"""
        SELECT
            billing_period,
            SUM(billed_cost)         AS billed,
            SUM(net_amortized_cost)  AS amortized
        FROM {LINES}
        WHERE billing_period IS NOT NULL
        GROUP BY 1
        ORDER BY 1
        """
    )
    out = {}
    for period, billed, amortized in rows:
        if billed:
            out[period] = (amortized or 0.0) / billed
    return out
