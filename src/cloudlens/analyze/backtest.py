"""Counterfactual backtesting — prove the saving, don't project it.

Every vendor projects savings. The industry openly admits there is no neutral
way to verify them, which is why five years of FinOps adoption has moved cloud
waste from 27-35% to... 27-35%.

We can do better with data the customer already has. Take the real line items.
Apply the proposed change to them. Recompute what the bill would have been.

The output stops being *"we estimate you'd save $6,200/month"* and becomes
*"had this been applied on 1 May, your actual May, June and July invoices would
have been $5,940, $6,310 and $6,180 lower — here is the arithmetic against your
own line items."* That is a rerun of history, and anyone can check it.

Counterfactuals are declared in the rule TOML alongside the patch, so rules stay
data:

    counterfactual = { kind = "remove", match = "usage_type LIKE '%IdleAddress%'" }
    counterfactual = { kind = "reprice", match = "...", to_usage_type = "..." }

Two honesty rules are enforced here, not left to the rule author:

  A backtest may never claim a saving larger than the line items it touched.
  A repriced backtest is only `measured` if the substitute rate was actually
  observed in this account; otherwise it is `derived` and says so.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from cloudlens.analyze.findings import Confidence, Finding
from cloudlens.ingest.cur import LINES
from cloudlens.model.ratecard import RateCard
from cloudlens.store import Store


@dataclass(frozen=True)
class PeriodOutcome:
    billing_period: str
    actual: float
    counterfactual: float

    @property
    def saved(self) -> float:
        return self.actual - self.counterfactual

    @property
    def saved_fraction(self) -> float:
        return self.saved / self.actual if self.actual else 0.0


@dataclass(frozen=True)
class Backtest:
    finding_id: str
    rule_id: str
    method: str
    periods: list[PeriodOutcome]
    confidence: Confidence
    caveats: list[str] = field(default_factory=list)
    unavailable: str | None = None

    @property
    def ran(self) -> bool:
        return self.unavailable is None and bool(self.periods)

    @property
    def total_saved(self) -> float:
        return sum(p.saved for p in self.periods)

    @property
    def monthly_saved(self) -> float:
        return self.total_saved / len(self.periods) if self.periods else 0.0

    def narrative(self) -> str:
        """The sentence that makes this checkable."""
        if not self.ran:
            return self.unavailable or "Backtest did not run."

        first = self.periods[0].billing_period
        amounts = ", ".join(f"${p.saved:,.2f}" for p in self.periods)
        periods = ", ".join(p.billing_period for p in self.periods)
        return (
            f"Had this been applied at the start of {first}, your actual "
            f"invoices for {periods} would have been {amounts} lower — "
            f"computed against your own line items."
        )


def run(
    store: Store,
    finding: Finding,
    spec: dict | None,
    rate_card: RateCard,
) -> Backtest:
    """Replay history with the change applied."""
    common = {"finding_id": finding.id, "rule_id": finding.rule_id}

    if not spec:
        return Backtest(
            method="",
            periods=[],
            confidence=Confidence.BOUNDED,
            unavailable=(
                "No counterfactual is defined for this rule, so the saving is "
                "an estimate rather than a replay of history."
            ),
            **common,
        )

    match = _fill(spec.get("match", ""), finding)
    if not match:
        return Backtest(
            method="", periods=[], confidence=Confidence.BOUNDED,
            unavailable="Counterfactual has no match expression.", **common,
        )

    kind = spec.get("kind")
    if kind == "remove":
        replacement = "0"
        method = "these line items would not have existed"
        confidence = Confidence.MEASURED
        caveats: list[str] = []
    elif kind == "reprice":
        priced = _substitute_rate(spec, rate_card)
        if priced is None:
            return Backtest(
                method="", periods=[], confidence=Confidence.BOUNDED,
                unavailable=(
                    f"No rate for {spec.get('to_usage_type')} has ever appeared "
                    "in this account, and no fallback ratio is defined, so the "
                    "repriced bill cannot be computed."
                ),
                **common,
            )
        rate, confidence, note = priced
        replacement = f"usage_amount * {rate}"
        method = f"these line items repriced at {rate:.6f} per unit"
        caveats = [note] if note else []
    else:
        return Backtest(
            method="", periods=[], confidence=Confidence.BOUNDED,
            unavailable=f"Unknown counterfactual kind {kind!r}.", **common,
        )

    rows = store.rows(
        f"""
        SELECT
            billing_period,
            SUM(billed_cost)                                    AS actual,
            SUM(CASE WHEN {match} THEN {replacement} ELSE billed_cost END)
                                                                AS counterfactual,
            SUM(CASE WHEN {match} THEN billed_cost ELSE 0 END)   AS touched
        FROM {LINES}
        WHERE billing_period IS NOT NULL
        GROUP BY 1
        ORDER BY 1
        """
    )

    periods = [
        PeriodOutcome(period, actual or 0.0, counterfactual or 0.0)
        for period, actual, counterfactual, _ in rows
    ]
    touched_total = sum(row[3] or 0.0 for row in rows)

    if not any(p.saved for p in periods):
        return Backtest(
            method=method, periods=[], confidence=confidence,
            unavailable=(
                "The counterfactual matched no billed line items, so there is "
                "nothing to replay."
            ),
            **common,
        )

    # A saving cannot exceed the cost of the line items it touched. If it does,
    # the counterfactual is modelling something it should not be.
    saved = sum(p.saved for p in periods)
    if saved > touched_total + 1e-6:
        return Backtest(
            method=method, periods=[], confidence=Confidence.BOUNDED,
            unavailable=(
                f"Counterfactual claims ${saved:,.2f} against only "
                f"${touched_total:,.2f} of matched line items. Refusing to "
                "report a saving larger than the spend it applies to."
            ),
            **common,
        )

    return Backtest(
        method=method,
        periods=periods,
        confidence=confidence,
        caveats=caveats,
        **common,
    )


def _substitute_rate(
    spec: dict, rate_card: RateCard
) -> tuple[float, Confidence, str] | None:
    """The rate the repriced line items would have been charged at.

    Preferring a rate this account has actually paid is the whole point: a
    published ratio is a reasonable model, but a rate observed in the customer's
    own bill is evidence.
    """
    target = spec.get("to_usage_type")
    if target:
        for rate in rate_card.rates:
            if rate.usage_type == target or (
                rate.usage_type and rate.usage_type.endswith(target)
            ):
                return (
                    rate.effective_rate,
                    Confidence.MEASURED,
                    f"Repriced at your observed {target} rate.",
                )

    ratio = spec.get("fallback_ratio")
    base = spec.get("from_usage_type")
    if ratio is None or not base:
        return None

    for rate in rate_card.rates:
        if rate.usage_type == base or (
            rate.usage_type and rate.usage_type.endswith(base)
        ):
            return (
                rate.effective_rate * float(ratio),
                Confidence.DERIVED,
                (
                    f"{target or 'The target'} has never appeared in this "
                    f"account's bill, so the replay uses the published ratio "
                    f"({ratio:g}x) applied to your observed {base} rate."
                ),
            )
    return None


def _fill(template: str, finding: Finding) -> str:
    """Render a match expression, quoting interpolated values."""
    values = {
        "resource_id": _quote(finding.resource_id or ""),
        **{
            key: _quote(value) if isinstance(value, str) else value
            for key, value in finding.detail.items()
            if not key.startswith("_")
        },
    }
    try:
        return template.format(**values)
    except (KeyError, IndexError, ValueError):
        return ""


def _quote(value: str) -> str:
    return value.replace("'", "''")


def run_all(
    store: Store, findings: list[Finding], rate_card: RateCard
) -> dict[str, Backtest]:
    return {
        finding.id: run(store, finding, finding.detail.get("_counterfactual"), rate_card)
        for finding in findings
    }
