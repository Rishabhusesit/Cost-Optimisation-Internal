"""Findings that only exist once you know the Free Tier allowances.

Two shapes, and the first is the reason this module exists.

**Marginally over.** A charge sitting just above a free allowance is the highest
return-per-effort finding in cloud cost work: the saving is one hundred per cent
of the charge, and the change is usually one number in one resource. It is also
completely invisible without the allowance — the line is small, so every tool
that ranks by absolute size buries it.

**Standing on a cliff.** Usage inside a 12-month allowance costs nothing today
and full price on the account's anniversary. That is not a saving, it is a
forecast, and it is reported as one.
"""

from __future__ import annotations

from cloudlens.analyze.findings import Confidence, Finding, Risk, WasteClass
from cloudlens.collect.freetier import Allowance
from cloudlens.ingest.cur import LINES
from cloudlens.store import Store

# Above this multiple of the allowance the workload has genuinely outgrown the
# free tier, and telling someone to shrink it back is bad advice rather than a
# cheap win.
MARGINAL_CEILING = 2.0


def analyse(
    store: Store,
    allowances: list[Allowance],
    *,
    months: int = 1,
    min_saving: float = 0.25,
) -> list[Finding]:
    """Findings that need the allowance as well as the bill."""
    if not allowances:
        return []

    findings: list[Finding] = []
    findings += _marginally_over(store, allowances, months, min_saving)
    findings += _expiring(store, allowances, months)
    return findings


def _billed(store: Store, usage_type: str, months: int) -> tuple[float, float]:
    """(monthly cost, monthly quantity) for a usage type, complete periods only."""
    row = store.one(
        f"""
        SELECT SUM(net_amortized_cost), SUM(usage_amount)
        FROM {LINES}
        WHERE usage_type LIKE ?
        """,
        [f"%{usage_type}%"],
    )
    if not row:
        return 0.0, 0.0
    divisor = max(months, 1)
    return (row[0] or 0.0) / divisor, (row[1] or 0.0) / divisor


def _marginally_over(
    store: Store, allowances: list[Allowance], months: int, min_saving: float
) -> list[Finding]:
    findings = []
    index = 0
    for allowance in allowances:
        # Deliberately not filtered on allowance.exceeded. The Free Tier API
        # reports usage *month to date*, so on the 6th of the month it shows
        # 20% of an allowance that the full month overshoots every time. The
        # API supplies the limit; the bill supplies what was actually used.
        cost, quantity = _billed(store, allowance.usage_type, months)
        if cost < min_saving or quantity <= 0:
            continue
        if quantity <= allowance.limit:
            continue

        multiple = quantity / allowance.limit if allowance.limit else 0.0
        if multiple > MARGINAL_CEILING:
            continue
        index += 1

        over = quantity - allowance.limit
        reduction = over / quantity if quantity else 0.0

        findings.append(
            Finding(
                id=f"free-tier-overspill-{index:03d}",
                rule_id="free-tier-marginal-overspill",
                title=f"{allowance.service} is just over its free allowance",
                waste_class=WasteClass.PRICE,
                monthly_saving=cost,
                confidence=Confidence.MEASURED,
                risk=Risk.MEDIUM,
                evidence=[
                    f"{quantity:,.0f} {allowance.unit} billed per month against a "
                    f"free allowance of {allowance.limit:,.0f} — "
                    f"{over:,.0f} over, or {multiple:.2f}x the allowance",
                    f"Every unit inside the allowance is free, so the entire "
                    f"${cost:,.2f}/month is the {reduction * 100:.0f}% of usage "
                    "that spills past it",
                    f"This allowance is {allowance.kind.lower()}",
                    "Small enough that any tool ranking by absolute size buries "
                    "it, yet the saving is the whole line",
                ],
                blast_radius=(
                    "Reducing provisioned capacity lowers the ceiling this "
                    "workload can burst to. If it genuinely needs the headroom, "
                    "throttling replaces a small bill with failed requests."
                ),
                rollback="Raise the provisioned capacity again. Takes effect immediately.",
                failure_statement=(
                    "Sizing a resource to fit a free allowance rather than to "
                    "fit its workload is a mistake if the workload is real. "
                    "Check the utilisation before shrinking anything — this "
                    "finding says the charge is avoidable, not that the capacity "
                    "is unnecessary."
                ),
                fix=(
                    f"Reduce usage to {allowance.limit:,.0f} {allowance.unit} or "
                    "below and the charge disappears entirely. For provisioned "
                    "capacity, on-demand billing is often the simpler answer."
                ),
                resource_id=allowance.usage_type,
                region=allowance.region,
                lens="AWS Well-Architected Framework",
                best_practice="COST07-BP01",
                detail={
                    "usage_type": allowance.usage_type,
                    "allowance": allowance.limit,
                    "billed_quantity": quantity,
                    "multiple": multiple,
                    "free_tier_type": allowance.kind,
                },
            )
        )
    return findings


def _expiring(
    store: Store, allowances: list[Allowance], months: int
) -> list[Finding]:
    """Usage that is free now and will not be after the anniversary."""
    expiring = [a for a in allowances if a.expires and a.used > 0]
    if not expiring:
        return []

    lines = [
        f"{a.service} {a.usage_type}: {a.used:,.0f} of {a.limit:,.0f} {a.unit}"
        for a in sorted(expiring, key=lambda a: -a.fraction_used)[:8]
    ]

    return [
        Finding(
            id="free-tier-expiry-001",
            rule_id="free-tier-expiry",
            title=f"{len(expiring)} allowance(s) expire on the account's anniversary",
            waste_class=WasteClass.INTENT,
            # Not a saving. Reporting a forecast as one would be exactly the
            # overstatement this tool exists to avoid.
            monthly_saving=0.0,
            confidence=Confidence.BOUNDED,
            risk=Risk.HIGH,
            evidence=[
                "These allowances are 12-month rather than always-free, so the "
                "usage below costs nothing today and full price afterwards:",
                *lines,
                "This is a forecast, not a saving — no figure is claimed because "
                "the cost depends on usage at the time it lapses",
            ],
            blast_radius="None. Nothing changes until the allowance lapses.",
            rollback="Not applicable.",
            failure_statement=(
                "If this account was created more than twelve months ago the "
                "allowances have already lapsed and this is stale. Confirm the "
                "creation date before planning around it."
            ),
            fix=(
                "Work out what these become at full price and budget for it, or "
                "move the workloads onto pricing that does not depend on a "
                "promotional allowance."
            ),
            lens="AWS Well-Architected Framework",
            best_practice="COST01-BP05",
            detail={"expiring": len(expiring)},
        )
    ]
