"""CUR column mapping.

Two CUR dialects exist in the wild and they name every column differently:

  legacy CUR  ->  "lineItem/NetUnblendedCost"   (slash, camelCase)
  CUR 2.0     ->  "line_item_net_unblended_cost" (snake_case, via Data Exports)

Everything downstream speaks our canonical names. This module is the only place
that knows about either dialect.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Dialect(str, Enum):
    LEGACY = "legacy"
    V2 = "v2"


# canonical -> (legacy column, v2 column)
COLUMNS: dict[str, tuple[str, str]] = {
    # identity / grouping
    "billing_period": ("bill/BillingPeriodStartDate", "bill_billing_period_start_date"),
    "payer_account_id": ("bill/PayerAccountId", "bill_payer_account_id"),
    "usage_account_id": ("lineItem/UsageAccountId", "line_item_usage_account_id"),
    "invoice_id": ("bill/InvoiceId", "bill_invoice_id"),
    "line_item_type": ("lineItem/LineItemType", "line_item_line_item_type"),
    "product_code": ("lineItem/ProductCode", "line_item_product_code"),
    "usage_type": ("lineItem/UsageType", "line_item_usage_type"),
    "operation": ("lineItem/Operation", "line_item_operation"),
    "resource_id": ("lineItem/ResourceId", "line_item_resource_id"),
    "usage_start": ("lineItem/UsageStartDate", "line_item_usage_start_date"),
    "region": ("product/region", "product_region"),
    "instance_type": ("product/instanceType", "product_instance_type"),
    # cost measures
    "usage_amount": ("lineItem/UsageAmount", "line_item_usage_amount"),
    "unblended_cost": ("lineItem/UnblendedCost", "line_item_unblended_cost"),
    "net_unblended_cost": ("lineItem/NetUnblendedCost", "line_item_net_unblended_cost"),
    # savings plans
    "sp_effective_cost": (
        "savingsPlan/SavingsPlanEffectiveCost",
        "savings_plan_savings_plan_effective_cost",
    ),
    "sp_net_effective_cost": (
        "savingsPlan/NetSavingsPlanEffectiveCost",
        "savings_plan_net_savings_plan_effective_cost",
    ),
    "sp_total_commitment": (
        "savingsPlan/TotalCommitmentToDate",
        "savings_plan_total_commitment_to_date",
    ),
    "sp_used_commitment": (
        "savingsPlan/UsedCommitment",
        "savings_plan_used_commitment",
    ),
    # reservations
    "ri_effective_cost": ("reservation/EffectiveCost", "reservation_effective_cost"),
    "ri_net_effective_cost": (
        "reservation/NetEffectiveCost",
        "reservation_net_effective_cost",
    ),
    "ri_arn": ("reservation/ReservationARN", "reservation_reservation_a_r_n"),
    "ri_unused_amort_upfront": (
        "reservation/UnusedAmortizedUpfrontFeeForBillingPeriod",
        "reservation_unused_amortized_upfront_fee_for_billing_period",
    ),
    "ri_unused_recurring": (
        "reservation/UnusedRecurringFee",
        "reservation_unused_recurring_fee",
    ),
    "ri_net_unused_amort_upfront": (
        "reservation/NetUnusedAmortizedUpfrontFeeForBillingPeriod",
        "reservation_net_unused_amortized_upfront_fee_for_billing_period",
    ),
    "ri_net_unused_recurring": (
        "reservation/NetUnusedRecurringFee",
        "reservation_net_unused_recurring_fee",
    ),
    # pricing metadata
    "pricing_term": ("pricing/term", "pricing_term"),
    "purchase_option": ("pricing/purchaseOption", "pricing_purchase_option"),
}

# Line item types that represent actual resource usage. Everything else (Tax,
# Credit, Refund, Fee, ...) must be excluded from rate derivation or the rate
# card is polluted by non-usage charges.
USAGE_LINE_ITEM_TYPES = (
    "Usage",
    "DiscountedUsage",
    "SavingsPlanCoveredUsage",
)


@dataclass(frozen=True)
class CurSchema:
    """Resolved mapping from canonical name -> the column present in this CUR."""

    dialect: Dialect
    present: dict[str, str]

    def col(self, canonical: str) -> str | None:
        """Quoted column expression, or None if the CUR lacks it."""
        actual = self.present.get(canonical)
        return f'"{actual}"' if actual else None

    def num(self, canonical: str) -> str:
        """Numeric column expression; 0 when the column is absent.

        Many CURs omit net_* columns entirely (no EDP/PPA) and the Savings Plan
        and reservation columns only appear once you own a commitment.
        """
        c = self.col(canonical)
        return f"COALESCE(TRY_CAST({c} AS DOUBLE), 0)" if c else "0"

    def has(self, canonical: str) -> bool:
        return canonical in self.present

    @property
    def has_net_columns(self) -> bool:
        """True when the CUR carries net_* costs, i.e. discounts are visible."""
        return self.has("net_unblended_cost")


def detect(columns: list[str]) -> CurSchema:
    """Work out which CUR dialect these columns are, and what's present."""
    lower = {c.lower(): c for c in columns}

    legacy_hits = sum(
        1 for legacy, _ in COLUMNS.values() if legacy.lower() in lower
    )
    v2_hits = sum(1 for _, v2 in COLUMNS.values() if v2.lower() in lower)

    if legacy_hits == 0 and v2_hits == 0:
        raise ValueError(
            "This does not look like a Cost and Usage Report — no recognised "
            f"CUR columns found among {len(columns)} columns."
        )

    dialect = Dialect.LEGACY if legacy_hits >= v2_hits else Dialect.V2
    idx = 0 if dialect is Dialect.LEGACY else 1

    present = {}
    for canonical, names in COLUMNS.items():
        actual = lower.get(names[idx].lower())
        if actual:
            present[canonical] = actual

    return CurSchema(dialect=dialect, present=present)


def net_amortized_expr(s: CurSchema) -> str:
    """SQL for net amortized cost — the one measure we use everywhere.

    This is the canonical formula (matching AWS Cloud Intelligence Dashboards).
    Getting it wrong is the classic CUR bug: naively adding unblended cost and
    Savings Plan effective cost double-counts every commitment-covered hour.

    Each line item type is claimed exactly once:
      - covered usage carries the amortized commitment cost
      - the recurring/upfront fee rows are zeroed (already counted above),
        except for the *unused* portion, which nothing else accounts for
      - RI-discounted usage carries the reservation's effective cost
    """
    lit = s.col("line_item_type")
    if not lit:
        # No line item type column: fall back to the plain net/unblended cost.
        return _preferred_unblended(s)

    unused_sp = f"({s.num('sp_total_commitment')} - {s.num('sp_used_commitment')})"

    if s.has_net_columns:
        sp_covered = s.num("sp_net_effective_cost")
        ri_discounted = s.num("ri_net_effective_cost")
        ri_unused = (
            f"({s.num('ri_net_unused_amort_upfront')} + "
            f"{s.num('ri_net_unused_recurring')})"
        )
    else:
        sp_covered = s.num("sp_effective_cost")
        ri_discounted = s.num("ri_effective_cost")
        ri_unused = (
            f"({s.num('ri_unused_amort_upfront')} + {s.num('ri_unused_recurring')})"
        )

    ri_arn = s.col("ri_arn")
    fee_guard = (
        f"WHEN {lit} = 'Fee' AND {ri_arn} IS NOT NULL AND {ri_arn} <> '' THEN 0"
        if ri_arn
        else ""
    )

    return f"""
        CASE
            WHEN {lit} = 'SavingsPlanCoveredUsage' THEN {sp_covered}
            WHEN {lit} = 'SavingsPlanRecurringFee' THEN {unused_sp}
            WHEN {lit} = 'SavingsPlanNegation'     THEN 0
            WHEN {lit} = 'SavingsPlanUpfrontFee'   THEN 0
            WHEN {lit} = 'DiscountedUsage'         THEN {ri_discounted}
            WHEN {lit} = 'RIFee'                   THEN {ri_unused}
            {fee_guard}
            ELSE {_preferred_unblended(s)}
        END
    """.strip()


def _preferred_unblended(s: CurSchema) -> str:
    """Net unblended when discounts are visible, otherwise plain unblended."""
    return (
        s.num("net_unblended_cost")
        if s.has_net_columns
        else s.num("unblended_cost")
    )


def invoice_total_expr(s: CurSchema) -> str:
    """SQL for what AWS actually billed — the reconciliation target.

    Deliberately *not* amortized. Amortization redistributes commitment costs
    across months, so it will not tie to a single month's invoice; unblended is
    what appeared on the bill that month.
    """
    return _preferred_unblended(s)
