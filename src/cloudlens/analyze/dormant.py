"""Spend on services nothing is using.

The bill cannot tell you this. Every finding derived from billing data alone
answers "is this configured wastefully" — a smaller instance, a cheaper storage
class, a free allowance you spilled past. All of them assume the thing is
wanted.

This asks the prior question. If nothing has requested, read, written or
connected to a service in a month, its configuration is beside the point and
the entire charge is the finding.

When enough of an account answers zero, the finding stops being per-service and
becomes one sentence about the account, because that is the decision actually
in front of someone: not "tune this" but "does any of this need to exist".
"""

from __future__ import annotations

from dataclasses import dataclass

from cloudlens.analyze.findings import Confidence, Finding, Risk, WasteClass
from cloudlens.collect.activity import Activity, ResourceActivity
from cloudlens.ingest.cur import LINES
from cloudlens.model import shape as shape_model
from cloudlens.store import Store

# Above this share of measurable spend showing no activity, the honest report
# is about the account rather than about each service in turn.
DORMANT_ACCOUNT_THRESHOLD = 0.60


@dataclass(frozen=True)
class Verdict:
    dormant_spend: float
    measured_spend: float
    total_spend: float
    idle_services: list[str]

    @property
    def dormant_fraction(self) -> float:
        return self.dormant_spend / self.measured_spend if self.measured_spend else 0.0

    @property
    def measurable_fraction(self) -> float:
        """How much of the bill we could check at all.

        Reported alongside the dormant share, because "100% of measurable
        spend" over a tiny denominator reads far stronger than it is.
        """
        return self.measured_spend / self.total_spend if self.total_spend else 0.0

    @property
    def account_looks_dormant(self) -> bool:
        return self.dormant_fraction >= DORMANT_ACCOUNT_THRESHOLD


def analyse(
    store: Store,
    activities: list[Activity],
    *,
    months: int = 1,
    min_saving: float = 0.50,
) -> tuple[list[Finding], Verdict]:
    idle = [a for a in activities if a.measured and a.idle]
    measured = [a for a in activities if a.measured]

    spend = _spend_by_service(store, months)
    dormant_spend = sum(spend.get(a.service, 0.0) for a in idle)
    measured_spend = sum(spend.get(a.service, 0.0) for a in measured)

    verdict = Verdict(
        dormant_spend=dormant_spend,
        measured_spend=measured_spend,
        total_spend=sum(spend.values()),
        idle_services=[a.service for a in idle],
    )

    findings = []
    for index, activity in enumerate(
        sorted(idle, key=lambda a: -spend.get(a.service, 0.0)), start=1
    ):
        cost = spend.get(activity.service, 0.0)
        if cost < min_saving:
            continue

        findings.append(
            Finding(
                id=f"dormant-{index:03d}",
                rule_id="service-with-no-activity",
                title=f"{activity.service} is billed but nothing is using it",
                waste_class=WasteClass.IDLE,
                monthly_saving=cost,
                confidence=Confidence.MEASURED,
                risk=Risk.HIGH,
                evidence=[
                    f"{activity.metric} over the last {activity.window_days} days: "
                    f"zero",
                    f"${cost:,.2f}/month is billed for capacity that did no work",
                    "This is measured from CloudWatch, not inferred from the "
                    "bill — the bill alone cannot distinguish a busy service "
                    "from a dormant one",
                ],
                blast_radius=(
                    "Removing the service removes the capability. If something "
                    "depends on it that has simply not run yet, it will fail "
                    "the next time it does."
                ),
                rollback=(
                    "Redeploy. How long that takes depends entirely on whether "
                    "the configuration is in code."
                ),
                failure_statement=(
                    "Zero activity over a month is strong evidence, not proof. "
                    "Seasonal work, disaster-recovery standby and anything "
                    "triggered by an event that has not happened all look "
                    "identical to abandonment from here."
                ),
                fix=(
                    f"Confirm nothing depends on {activity.service}, then delete "
                    "it. If it is needed but only occasionally, move it to "
                    "something that costs nothing at rest."
                ),
                resource_id=activity.service,
                lens="AWS Well-Architected Framework",
                best_practice="COST04-BP02",
                detail={
                    "service": activity.service,
                    "metric": activity.metric,
                    "window_days": activity.window_days,
                },
            )
        )

    if verdict.account_looks_dormant and len(idle) >= 2:
        findings.insert(0, _account_finding(verdict, activities))

    return findings, verdict


def per_resource(
    store: Store,
    resources: list[ResourceActivity],
    *,
    months: int = 1,
    min_saving: float = 0.50,
    profile: str | None = None,
    regions: tuple[str, ...] = (),
) -> list[Finding]:
    """Individual resources doing nothing, inside services that are busy.

    A service-level total answers "is anything using this", which hides the
    case that matters most: nine dead instances beside one busy one look
    exactly like ten healthy ones.

    Pricing needs resource-level cost, which only the billing export carries.
    Without it the resource is still named — knowing *which* instance is idle
    is useful even when we cannot say what it costs — but no figure is claimed.
    """
    idle = [r for r in resources if r.idle]
    if not idle:
        return []

    cost_by_resource = _spend_by_resource(store, months)

    # Without a billing export the bill carries no resource ids, so every idle
    # resource used to be demoted to an unpriced footnote — including, on a
    # real account, an RDS instance a competing report led with at $61.32.
    # Finding something and being unable to price it reads to the user exactly
    # like not finding it. The service API knows the shape, the bill knows the
    # rate for that shape, and together they price it exactly.
    unpriced = [r.resource for r in idle if r.resource not in cost_by_resource]
    shapes, population = (
        shape_model.describe(unpriced, profile=profile, regions=regions)
        if unpriced else ({}, {})
    )
    basis: dict[str, str] = {}
    for name, found in shapes.items():
        priced_at = shape_model.price(
            store, found,
            sharing=population.get((found.region, found.usage_type_fragment), 1),
            months=months,
        )
        if priced_at:
            cost_by_resource[name] = priced_at[0]
            basis[name] = f"{found.detail} — {priced_at[1]}"

    findings = []

    for index, resource in enumerate(
        sorted(idle, key=lambda r: -cost_by_resource.get(r.resource, 0.0)), start=1
    ):
        cost = cost_by_resource.get(resource.resource, 0.0)
        priced = cost >= min_saving
        if cost_by_resource and not priced:
            continue

        findings.append(
            Finding(
                id=f"idle-resource-{index:03d}",
                rule_id="resource-with-no-activity",
                title=f"{resource.resource} is running but doing nothing",
                waste_class=WasteClass.IDLE,
                monthly_saving=cost if priced else 0.0,
                confidence=Confidence.MEASURED if priced else Confidence.BOUNDED,
                risk=Risk.HIGH,
                evidence=[
                    f"{resource.metric} over {resource.window_days} days: zero, "
                    f"in {resource.region}",
                    (
                        f"${cost:,.2f}/month for this resource"
                        + (f" — {basis[resource.resource]}"
                           if resource.resource in basis else "")
                        if priced
                        else "Cost Explorer reports no per-resource cost and the "
                        "service API did not describe this one, so it is named "
                        "but not priced"
                    ),
                    "Its service is otherwise active, so a service-level check "
                    "would have missed this entirely",
                ],
                blast_radius=(
                    "Whatever this resource serves loses it. It is idle, not "
                    "necessarily unwanted."
                ),
                rollback="Recreate it, if its configuration is in code.",
                failure_statement=(
                    "Zero activity for a month is strong evidence and not proof. "
                    "A standby, a failover target and something waiting on a "
                    "release all look identical from here."
                ),
                fix=f"Confirm nothing depends on {resource.resource}, then stop or delete it.",
                resource_id=resource.resource,
                region=resource.region,
                lens="AWS Well-Architected Framework",
                best_practice="COST04-BP02",
                detail={
                    "service": resource.service,
                    "resource": resource.resource,
                    "metric": resource.metric,
                },
            )
        )
    return findings


def _spend_by_resource(store: Store, months: int) -> dict[str, float]:
    """Per-resource cost, when the bill carries resource ids at all."""
    rows = store.rows(
        f"""
        SELECT resource_id, SUM(net_amortized_cost)
        FROM {LINES}
        WHERE resource_id IS NOT NULL AND resource_id <> ''
        GROUP BY 1
        """
    )
    divisor = max(months, 1)
    out: dict[str, float] = {}
    for resource_id, total in rows:
        out[resource_id] = (total or 0.0) / divisor
        # Bills name resources by ARN; CloudWatch names them by id.
        tail = str(resource_id).rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        if tail and tail != resource_id:
            out[tail] = out.get(tail, 0.0) + (total or 0.0) / divisor
    return out


def _account_finding(verdict: Verdict, activities: list[Activity]) -> Finding:
    """One sentence about the account, because that is the real decision."""
    lines = [a.describe() for a in activities if a.measured]

    return Finding(
        id="dormant-account-001",
        rule_id="account-appears-dormant",
        title="Nothing we can measure in this account is being used",
        waste_class=WasteClass.INTENT,
        # Not summed with the per-service findings; this is the same money
        # described at a different altitude, and adding both would double-count.
        monthly_saving=0.0,
        confidence=Confidence.MEASURED,
        risk=Risk.HIGH,
        evidence=[
            f"Every service we could check recorded no activity at all in the "
            f"last 30 days — {verdict.dormant_fraction * 100:.0f}% of the "
            f"${verdict.measured_spend:,.2f}/month we can measure",
            f"We could only measure ${verdict.measured_spend:,.2f} of the "
            f"${verdict.total_spend:,.2f}/month bill "
            f"({verdict.measurable_fraction * 100:.0f}%); the rest is services "
            "with no single metric that means 'somebody used this'",
            *lines,
            "The individual findings below describe how to tune this account. "
            "The question this raises is whether it should exist.",
        ],
        blast_radius=(
            "Closing or emptying an account is not reversible in the way a "
            "configuration change is."
        ),
        rollback="Rebuild from infrastructure code, if it exists.",
        failure_statement=(
            "An account can be idle and still be needed — a staging environment "
            "between releases, a disaster-recovery target, something waiting on "
            "a launch. Zero activity says nobody used it, not that nobody will."
        ),
        fix=(
            "Establish who owns this account and what it is for. If the answer "
            "is 'nothing any more', deleting it saves the whole bill rather "
            "than the fraction the individual findings add up to."
        ),
        lens="AWS Well-Architected Framework",
        best_practice="COST02-BP05",
        detail={"dormant_fraction": verdict.dormant_fraction},
    )


def _spend_by_service(store: Store, months: int) -> dict[str, float]:
    rows = store.rows(
        f"""
        SELECT product_code, SUM(net_amortized_cost)
        FROM {LINES}
        WHERE product_code IS NOT NULL AND product_code <> ''
        GROUP BY 1
        """
    )
    divisor = max(months, 1)
    return {name: (total or 0.0) / divisor for name, total in rows}
