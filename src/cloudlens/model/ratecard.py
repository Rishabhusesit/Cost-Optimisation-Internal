"""Effective rate card.

The AWS Price List API is documented as "for informational purposes only", and
where it disagrees with the pricing page, AWS charges the pricing page. Any
customer with an EDP, a private pricing agreement, credits or commitments does
not pay list price — commonly 20-40% off.

So we do not price findings from a published price list. We recover what this
customer *actually* pays, from their own billing data:

    effective_rate = net_amortized_cost / usage_amount

grouped by the dimensions that determine price. Everything downstream prices
against this. List price is used only for usage types that have never appeared
in the CUR, and any such figure is labelled.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from cloudlens.ingest.cur import LINES
from cloudlens.schema import USAGE_LINE_ITEM_TYPES
from cloudlens.store import Store

TABLE = "rate_card"

# Below this much observed usage a derived rate is too noisy to price against.
MIN_USAGE_AMOUNT = 1e-6
# Rates seen on fewer than this many line items are marked low confidence.
SPARSE_LINE_ITEMS = 5


class RateConfidence(str, Enum):
    """How much weight a derived rate can carry.

    Mirrors the report's confidence tiers: measured rates come from the
    customer's own billing data; bounded rates exist but are too sparse to
    trust for pricing a finding on their own.
    """

    MEASURED = "measured"
    SPARSE = "sparse"


@dataclass(frozen=True)
class Rate:
    product_code: str
    usage_type: str
    region: str | None
    instance_type: str | None
    purchase_option: str | None
    effective_rate: float
    usage_amount: float
    net_amortized_cost: float
    line_items: int
    confidence: RateConfidence

    @property
    def key(self) -> tuple:
        return (
            self.product_code,
            self.usage_type,
            self.region,
            self.instance_type,
            self.purchase_option,
        )


@dataclass(frozen=True)
class RateCard:
    rates: list[Rate]
    billing_periods: list[str]

    def __len__(self) -> int:
        return len(self.rates)

    def lookup(
        self,
        product_code: str,
        usage_type: str,
        *,
        region: str | None = None,
        instance_type: str | None = None,
        purchase_option: str | None = None,
    ) -> Rate | None:
        """Most specific match first, then progressively looser."""
        wanted = (product_code, usage_type)
        candidates = [
            r for r in self.rates if (r.product_code, r.usage_type) == wanted
        ]
        if not candidates:
            return None

        for attr, value in (
            ("region", region),
            ("instance_type", instance_type),
            ("purchase_option", purchase_option),
        ):
            if value is None:
                continue
            narrowed = [c for c in candidates if getattr(c, attr) == value]
            if narrowed:
                candidates = narrowed

        # Prefer the rate backed by the most observed usage.
        return max(candidates, key=lambda r: r.usage_amount)

    @property
    def measured(self) -> list[Rate]:
        return [r for r in self.rates if r.confidence is RateConfidence.MEASURED]


def derive(store: Store, *, billing_period: str | None = None) -> RateCard:
    """Build the rate card from the ingested CUR."""
    usage_types = ", ".join(f"'{t}'" for t in USAGE_LINE_ITEM_TYPES)
    where = [
        f"line_item_type IN ({usage_types})",
        f"usage_amount > {MIN_USAGE_AMOUNT}",
    ]
    params: list = []
    if billing_period:
        where.append("billing_period = ?")
        params.append(billing_period)

    rows = store.rows(
        f"""
        SELECT
            product_code,
            usage_type,
            region,
            instance_type,
            purchase_option,
            SUM(usage_amount)        AS usage_amount,
            SUM(net_amortized_cost)  AS net_amortized_cost,
            COUNT(*)                 AS line_items
        FROM {LINES}
        WHERE {' AND '.join(where)}
        GROUP BY 1, 2, 3, 4, 5
        HAVING SUM(usage_amount) > {MIN_USAGE_AMOUNT}
        ORDER BY net_amortized_cost DESC
        """,
        params,
    )

    rates = []
    for (
        product_code,
        usage_type,
        region,
        instance_type,
        purchase_option,
        usage_amount,
        cost,
        line_items,
    ) in rows:
        rates.append(
            Rate(
                product_code=product_code,
                usage_type=usage_type,
                region=region,
                instance_type=instance_type,
                purchase_option=purchase_option,
                effective_rate=cost / usage_amount,
                usage_amount=usage_amount,
                net_amortized_cost=cost,
                line_items=line_items,
                confidence=(
                    RateConfidence.MEASURED
                    if line_items >= SPARSE_LINE_ITEMS
                    else RateConfidence.SPARSE
                ),
            )
        )

    periods = [
        r[0]
        for r in store.rows(
            f"SELECT DISTINCT billing_period FROM {LINES} "
            "WHERE billing_period IS NOT NULL ORDER BY 1"
        )
    ]
    return RateCard(rates=rates, billing_periods=periods)


def effective_discount(store: Store, *, billing_period: str | None = None) -> float | None:
    """Observed rate discount off public on-demand cost, as a fraction.

    Derived by comparing net (post-discount) to gross (pre-discount) cost on the
    same usage line items. Returns None when the CUR carries no net columns,
    which means no EDP/PPA is visible and list price is what this customer pays.

    Restricted to usage rows on purpose. Credits and refunds also reduce the
    bill, but they are one-off adjustments rather than a negotiated *rate*, and
    including them would inflate the discount we then price findings against —
    overstating savings in exactly the direction we are trying to avoid.
    """
    usage_types = ", ".join(f"'{t}'" for t in USAGE_LINE_ITEM_TYPES)
    where = [f"line_item_type IN ({usage_types})"]
    params: list = []
    if billing_period:
        where.append("billing_period = ?")
        params.append(billing_period)

    row = store.one(
        f"""
        SELECT SUM(unblended_cost), SUM(billed_cost)
        FROM {LINES}
        WHERE {' AND '.join(where)}
        """,
        params,
    )
    if not row:
        return None
    gross, net = row
    if not gross or gross <= 0:
        return None
    discount = 1.0 - (net / gross)
    # Tiny deltas are rounding, not a negotiated discount.
    return discount if abs(discount) > 1e-9 else 0.0
