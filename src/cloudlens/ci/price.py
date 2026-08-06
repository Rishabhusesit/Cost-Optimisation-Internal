"""Price a planned change at the customer's own rates.

This is where we differ from every other pre-deploy cost estimator. Infracost
and its descendants price from a public price list, so their figure is wrong for
any customer with an EDP or a private pricing agreement — commonly by 20-40%,
always in the direction of overstating.

We price from the rate card derived from this account's own CUR. And when we
have never seen a usage type in that account, we say **unpriced** rather than
falling back to list. An honest gap beats a confident wrong number: the whole
product rests on figures the reader can trust.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from cloudlens.ci.plan import PlannedChange
from cloudlens.model.ratecard import RateCard

HOURS_PER_MONTH = 730


class Pricing(str, Enum):
    MEASURED = "measured"    # priced from a rate observed in this account
    UNPRICED = "unpriced"    # no rate observed — we decline to guess
    UNSUPPORTED = "unsupported"  # we have no cost model for this resource type


@dataclass(frozen=True)
class Estimate:
    change: PlannedChange
    monthly_delta: float          # positive = costs more
    pricing: Pricing
    usage_type: str | None = None
    quantity: float = 0.0
    unit: str = ""
    note: str = ""

    @property
    def priced(self) -> bool:
        return self.pricing is Pricing.MEASURED


@dataclass(frozen=True)
class PlanEstimate:
    estimates: list[Estimate]

    @property
    def monthly_delta(self) -> float:
        """Only counts what we could actually price."""
        return sum(e.monthly_delta for e in self.estimates if e.priced)

    @property
    def priced(self) -> list[Estimate]:
        return [e for e in self.estimates if e.priced]

    @property
    def unpriced(self) -> list[Estimate]:
        return [e for e in self.estimates if e.pricing is Pricing.UNPRICED]

    @property
    def unsupported(self) -> list[Estimate]:
        return [e for e in self.estimates if e.pricing is Pricing.UNSUPPORTED]

    @property
    def has_gaps(self) -> bool:
        """Whether the headline figure understates the true change."""
        return bool(self.unpriced or self.unsupported)


# resource type -> (usage-type template, quantity function, unit)
#
# Quantity is per month. Instance-hours use 730, the conventional month.
_MODELS: dict[str, tuple[str, str, str]] = {
    "aws_instance": ("BoxUsage:{instance_type}", "hours", "hours"),
    "aws_db_instance": ("InstanceUsage:{instance_class}", "hours", "hours"),
    "aws_ebs_volume": ("EBS:VolumeUsage.{type}", "size", "GB-month"),
    "aws_nat_gateway": ("NatGateway-Hours", "hours", "hours"),
    "aws_eip": ("ElasticIP:IdleAddress", "hours", "hours"),
    "aws_lb": ("LoadBalancerUsage", "hours", "hours"),
    "aws_elasticache_cluster": ("NodeUsage:{node_type}", "hours", "hours"),
}

# Defaults Terraform applies when the attribute is omitted.
_ATTRIBUTE_DEFAULTS = {"type": "gp3"}


def estimate(
    changes: list[PlannedChange], rate_card: RateCard, *, region: str | None = None
) -> PlanEstimate:
    return PlanEstimate(
        estimates=[_estimate_one(c, rate_card, region) for c in changes]
    )


def _estimate_one(
    change: PlannedChange, rate_card: RateCard, region: str | None
) -> Estimate:
    model = _MODELS.get(change.resource_type)
    if model is None:
        return Estimate(
            change=change,
            monthly_delta=0.0,
            pricing=Pricing.UNSUPPORTED,
            note=f"No cost model for {change.resource_type}.",
        )

    # The cost of a change is the *difference* between the two states, not the
    # cost of the end state. Pricing `after` alone would report a tag edit on a
    # large instance as a five-figure increase, and one wrong number like that
    # is enough for a team to stop believing the tool.
    after = _cost_of(change.after, model, rate_card, region)
    before = _cost_of(change.before, model, rate_card, region)

    if change.action == "create":
        outcome, sign = after, 1.0
    elif change.is_deletion:
        outcome, sign = before, -1.0
    else:  # update or replace
        outcome, sign = after, 1.0

    if outcome.problem:
        return Estimate(
            change=change,
            monthly_delta=0.0,
            pricing=Pricing.UNPRICED,
            usage_type=outcome.usage_type,
            quantity=outcome.quantity,
            unit=model[2],
            note=outcome.problem,
        )

    monthly = sign * outcome.cost
    if change.action in ("update", "replace") and not before.problem:
        monthly = after.cost - before.cost

    return Estimate(
        change=change,
        monthly_delta=monthly,
        pricing=Pricing.MEASURED,
        usage_type=outcome.usage_type,
        quantity=outcome.quantity,
        unit=model[2],
        note=(
            "No change to the priced attributes."
            if change.action in ("update", "replace") and abs(monthly) < 0.005
            else ""
        ),
    )


@dataclass(frozen=True)
class _Priced:
    cost: float = 0.0
    usage_type: str | None = None
    quantity: float = 0.0
    problem: str | None = None


def _cost_of(
    attributes: dict | None, model: tuple[str, str, str], rate_card: RateCard,
    region: str | None,
) -> _Priced:
    """Monthly cost of one state of a resource."""
    if not attributes:
        return _Priced()

    template, quantity_kind, _ = model
    try:
        usage_type = template.format(
            **{
                **_ATTRIBUTE_DEFAULTS,
                **{k: v for k, v in attributes.items() if v is not None},
            }
        )
    except KeyError as exc:
        return _Priced(
            problem=f"Plan does not specify {exc.args[0]}, so the usage type is unknown."
        )

    quantity = (
        HOURS_PER_MONTH
        if quantity_kind == "hours"
        else float(attributes.get("size") or 0)
    )
    if quantity <= 0:
        return _Priced(
            usage_type=usage_type,
            problem="Plan does not specify a size, so the quantity is unknown.",
        )

    rate = _lookup(rate_card, usage_type, region)
    if rate is None:
        return _Priced(
            usage_type=usage_type,
            quantity=quantity,
            problem=(
                f"No rate for {usage_type} has ever appeared in this account's "
                "bill, so we cannot price it from your negotiated rates. "
                "We decline to substitute public pricing."
            ),
        )

    return _Priced(
        cost=rate.effective_rate * quantity,
        usage_type=usage_type,
        quantity=quantity,
    )


def _lookup(rate_card: RateCard, usage_type: str, region: str | None):
    """Find a rate for this usage type, ignoring the region prefix.

    CUR usage types carry a regional prefix outside us-east-1 — "EUW1-BoxUsage:
    m5.large" — so an exact match would miss every non-Virginia account.
    """
    for rate in rate_card.rates:
        if rate.usage_type == usage_type:
            if region is None or rate.region == region:
                return rate
    for rate in rate_card.rates:
        if rate.usage_type and rate.usage_type.endswith(usage_type):
            return rate
    return None
