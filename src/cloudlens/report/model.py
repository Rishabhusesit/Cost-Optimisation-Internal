"""The report data model.

Assembled once, rendered many ways. Every renderer reads this, so the terminal,
the spreadsheet and the HTML page cannot disagree with each other.

Section order is deliberate and follows DESIGN.md 9: the data-quality section
comes *second*, before any findings. Leading with what we could not see is the
strongest trust signal available and it costs us nothing — and it means every
number that follows is already qualified by the time the reader reaches it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from cloudlens.analyze.findings import Finding, bounds, by_class, expected_value
from cloudlens.model.provenance import Coverage, Rung, question_for
from cloudlens.model.ratecard import RateCard
from cloudlens.model.reconcile import Reconciliation, Verdict


@dataclass(frozen=True)
class Caveat:
    """Something the reader must know before trusting a number."""

    severity: str  # "blocking" | "warning" | "note"
    message: str


@dataclass(frozen=True)
class Report:
    generated_at: datetime
    cur_source: str
    cur_dialect: str
    line_items: int
    billing_periods: list[str]
    reconciliation: Reconciliation
    rate_card: RateCard
    coverage: Coverage
    effective_discount: float | None
    repo_root: str | None
    findings: list[Finding] = field(default_factory=list)
    backtests: dict = field(default_factory=dict)
    caveats: list[Caveat] = field(default_factory=list)

    @property
    def proved_monthly_saving(self) -> float:
        """Savings replayed against the real bill, not estimated."""
        return sum(b.monthly_saved for b in self.backtests.values() if b.ran)

    @property
    def proved_count(self) -> int:
        return sum(1 for b in self.backtests.values() if b.ran)

    # --- savings ------------------------------------------------------

    @property
    def expected_monthly_saving(self) -> float:
        """Confidence-weighted, not the optimistic sum every vendor quotes."""
        return expected_value(self.findings)

    @property
    def saving_bounds(self) -> tuple[float, float]:
        return bounds(self.findings)

    def savings_by_class(self):
        return by_class(self.findings)

    # --- headline numbers ---------------------------------------------

    @property
    def total_cost(self) -> float:
        return self.coverage.total_cost

    @property
    def figures_are_trustworthy(self) -> bool:
        return self.reconciliation.figures_are_trustworthy

    @property
    def attributed_fraction(self) -> float:
        return self.coverage.attributed_fraction

    @property
    def unattributed_cost(self) -> float:
        return sum(a.cost for a in self.coverage.unattributed)

    # --- section builders ---------------------------------------------

    def data_quality_rows(self) -> list[tuple[str, str, str]]:
        """(check, status, what it means) — the section that comes second."""
        rows: list[tuple[str, str, str]] = []

        recon = self.reconciliation.verdict
        rows.append(
            (
                "Reconciled to invoice",
                {
                    Verdict.PASS: "yes",
                    Verdict.FAIL: "NO — mismatch",
                    Verdict.NO_REFERENCE: "no invoice supplied",
                    Verdict.IN_PROGRESS: "month still running",
                }[recon],
                {
                    Verdict.PASS: "Computed spend ties to the real bill.",
                    Verdict.FAIL: (
                        "Our total disagrees with the invoice. Every figure "
                        "below is provisional until this is explained."
                    ),
                    Verdict.NO_REFERENCE: (
                        "No invoice totals were provided, so nothing has been "
                        "verified against the real bill."
                    ),
                    Verdict.IN_PROGRESS: (
                        "Every billing period is still open. The CUR and Cost "
                        "Explorer refresh at different times, so an in-flight "
                        "month differs between them for reasons unrelated to "
                        "our arithmetic."
                    ),
                }[recon],
            )
        )

        rows.append(
            (
                "Negotiated rates visible",
                "yes" if self.effective_discount else "no",
                (
                    f"Rates derived from your own billing data "
                    f"({self.effective_discount * 100:.1f}% below public pricing)."
                    if self.effective_discount
                    else "No net_* columns in the CUR: no enterprise discount is "
                    "visible, so rates equal public pricing."
                ),
            )
        )

        rows.append(
            (
                "Source code available",
                "yes" if self.repo_root else "no",
                (
                    f"Ownership resolved from code at {self.repo_root}."
                    if self.repo_root
                    else "No repo supplied. Code is the only ownership source that "
                    "outlives CloudTrail's 90-day window; without it coverage "
                    "depends entirely on tags."
                ),
            )
        )

        pool = self.coverage.unallocated_pool
        rows.append(
            (
                "Line items with a resource id",
                "partial" if pool else "all",
                (
                    f"${pool:,.2f} of spend carries no resource id at all "
                    "(fees, tax, per-request charges). Reported as an "
                    "unallocated pool rather than split by a guess."
                    if pool
                    else "Every line item carries a resource id."
                ),
            )
        )

        rows.append(
            (
                "Billing periods covered",
                str(len(self.billing_periods)),
                ", ".join(self.billing_periods) or "none",
            )
        )
        return rows

    def coverage_rows(self) -> list[tuple[str, str, float, float]]:
        """(rung, source, spend, share) including the honest residual rows."""
        total = self.total_cost or 1.0
        rows = [
            (str(int(rung)), rung.label, cost, cost / total)
            for rung, cost in self.coverage.by_rung().items()
        ]
        if self.unattributed_cost:
            rows.append(
                ("—", "no owner found", self.unattributed_cost,
                 self.unattributed_cost / total)
            )
        if self.coverage.unallocated_pool:
            rows.append(
                ("—", "no resource id on the line item",
                 self.coverage.unallocated_pool,
                 self.coverage.unallocated_pool / total)
            )
        return rows

    def open_questions(self, limit: int | None = None) -> list[str]:
        pending = self.coverage.unattributed
        if limit is not None:
            pending = pending[:limit]
        return [question_for(a) for a in pending]


def build(
    *,
    cur_source: str,
    cur_dialect: str,
    line_items: int,
    billing_periods: list[str],
    reconciliation: Reconciliation,
    rate_card: RateCard,
    coverage: Coverage,
    effective_discount: float | None,
    repo_root: str | None,
    findings: list[Finding] | None = None,
    backtests: dict | None = None,
) -> Report:
    findings = findings or []
    backtests = backtests or {}
    caveats: list[Caveat] = []

    if reconciliation.verdict is Verdict.FAIL:
        caveats.append(
            Caveat(
                "blocking",
                "Reconciliation failed. Publishing the discrepancy rather than "
                "savings figures — see the reconciliation section.",
            )
        )
    elif reconciliation.verdict is Verdict.IN_PROGRESS:
        caveats.append(
            Caveat(
                "warning",
                "No billing period has closed yet, so nothing could be "
                "reconciled against a real invoice.",
            )
        )
    elif reconciliation.verdict is Verdict.NO_REFERENCE:
        caveats.append(
            Caveat(
                "warning",
                "Nothing was reconciled against a real invoice. Supply invoice "
                "totals to verify these figures.",
            )
        )

    if effective_discount is None or effective_discount == 0:
        # Two different situations, and calling both "this CUR" told a
        # first-time user with no billing export that their CUR was missing
        # columns. They do not have a CUR; that is why they are on this path.
        from_export = bool(cur_source) and cur_source.lower() != "cost explorer"
        caveats.append(
            Caveat(
                "warning",
                "No negotiated discount is visible in this billing export, so "
                "rates are public pricing. If this account has an EDP or "
                "private pricing agreement, the export is missing its net_* "
                "columns."
                if from_export else
                "Cost Explorer does not expose negotiated rates, so rates here "
                "are public pricing. On an account with an EDP or private "
                "pricing agreement that overstates every finding — a billing "
                "export carries the net_* columns that fix it.",
            )
        )

    if repo_root is None:
        caveats.append(
            Caveat(
                "warning",
                "No source code was read, so ownership rests on tags alone. "
                "Tags are optional, only 12 months retroactive, and frequently "
                "stale; code is neither.",
            )
        )

    if coverage.attributed_fraction < 0.8:
        caveats.append(
            Caveat(
                "note",
                f"Only {coverage.attributed_fraction * 100:.0f}% of spend has an "
                "owner. The open questions section lists what is blocking the rest.",
            )
        )

    if findings and reconciliation.verdict is not Verdict.PASS:
        caveats.append(
            Caveat(
                "blocking",
                f"{len(findings)} finding(s) are priced against rates that have "
                "not been reconciled to a real invoice. Treat every saving "
                "figure below as provisional.",
            )
        )

    return Report(
        generated_at=datetime.now(timezone.utc),
        cur_source=cur_source,
        cur_dialect=cur_dialect,
        line_items=line_items,
        billing_periods=billing_periods,
        reconciliation=reconciliation,
        rate_card=rate_card,
        coverage=coverage,
        effective_discount=effective_discount,
        repo_root=repo_root,
        findings=findings,
        backtests=backtests,
        caveats=caveats,
    )
