"""Stop two findings claiming the same money.

Analyzers run independently and do not know about each other, which is what
keeps them simple — but it means the same spend can be claimed twice. A dormant
DynamoDB table and a DynamoDB table sitting just over its free allowance are
both true, both measured, and both about the same $3.87.

Summing them produced $7.28 of "savings" on a service that costs $3.87. That is
precisely the overstatement this tool exists to avoid, arrived at honestly.

The advice contradicted itself too: one finding said delete it, the other said
resize it. If nothing is using a service, how it is configured does not matter,
so the more fundamental finding should win and the other should be suppressed
rather than shown alongside.

Two rules:

  A service's findings can never sum to more than the service costs.
  Where findings overlap, the one that supersedes the others survives.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from cloudlens.analyze.findings import Finding
from cloudlens.ingest.cur import LINES
from cloudlens.store import Store

# Ordered most to least fundamental. A finding earlier in this list makes the
# later ones moot: there is no point resizing something you are deleting.
PRECEDENCE = (
    "account-appears-dormant",
    "service-with-no-activity",
    "client-vpn-no-connections",
    "idle-nat-gateway",
    "idle-elastic-ip",
    "provisioned-beyond-use",
    "free-tier-marginal-overspill",
    "gp2-to-gp3",
    "s3-no-lifecycle",
)


@dataclass(frozen=True)
class Suppression:
    finding_id: str
    superseded_by: str
    reason: str


def _rank(rule_id: str) -> int:
    try:
        return PRECEDENCE.index(rule_id)
    except ValueError:
        return len(PRECEDENCE)


def apply(
    store: Store, findings: list[Finding], *, months: int = 1
) -> tuple[list[Finding], list[Suppression]]:
    """Drop findings whose money is already claimed by a stronger one."""
    spend = _spend_by_service(store, months)
    kept: list[Finding] = []
    suppressed: list[Suppression] = []

    # Group by the service each finding is about. Findings with no service
    # attached are passed through untouched — we cannot reason about overlap
    # we cannot see.
    by_service: dict[str, list[Finding]] = {}
    for finding in findings:
        service = _service_of(finding)
        if service is None:
            kept.append(finding)
        else:
            by_service.setdefault(service, []).append(finding)

    for service, group in by_service.items():
        group = sorted(group, key=lambda f: (_rank(f.rule_id), -f.monthly_saving))
        budget = spend.get(service)
        claimed = 0.0
        winning_rank: int | None = None

        for finding in group:
            if finding.monthly_saving == 0:
                kept.append(finding)          # headlines claim nothing
                continue

            rank = _rank(finding.rule_id)

            # A less fundamental finding is suppressed outright once a stronger
            # one has fired for this service — not trimmed to the leftover
            # budget. Trimming would leave "delete it" and "resize it for the
            # remaining $0.46" side by side, which is contradictory advice
            # dressed up as arithmetic.
            if winning_rank is not None and rank > winning_rank:
                suppressed.append(
                    Suppression(
                        finding_id=finding.id,
                        superseded_by=kept[-1].id if kept else "a stronger finding",
                        reason=(
                            f"A more fundamental finding already applies to "
                            f"{service}. There is no point acting on this one "
                            "as well, and counting both would claim the same "
                            "money twice."
                        ),
                    )
                )
                continue

            if budget is not None and claimed + finding.monthly_saving > budget + 0.01:
                remaining = max(budget - claimed, 0.0)
                winner = next(
                    (f.id for f in group if f.monthly_saving > 0 and f is not finding),
                    "a stronger finding",
                )
                if remaining < 0.01:
                    suppressed.append(
                        Suppression(
                            finding_id=finding.id,
                            superseded_by=winner,
                            reason=(
                                f"{service} costs ${budget:,.2f}/month and that "
                                "is already fully claimed. Counting this too "
                                "would report a saving larger than the spend."
                            ),
                        )
                    )
                    continue
                # Partially overlapping: keep it, but only for what is left.
                finding = replace(finding, monthly_saving=remaining)

            claimed += finding.monthly_saving
            winning_rank = rank if winning_rank is None else winning_rank
            kept.append(finding)

    kept.sort(key=lambda f: f.priority, reverse=True)
    return kept, suppressed


def _service_of(finding: Finding) -> str | None:
    service = finding.detail.get("service")
    if service:
        return str(service)
    # Free Tier findings carry the usage type; map it back by prefix.
    usage_type = finding.detail.get("usage_type")
    if usage_type and "CapacityUnit" in str(usage_type):
        return "Amazon DynamoDB"
    return None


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
