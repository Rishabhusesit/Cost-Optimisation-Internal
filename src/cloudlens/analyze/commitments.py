"""What a Savings Plan would actually save, according to AWS.

The first version of this was a rule that took 20% of EC2 BoxUsage. It was
wrong twice over, and a competing report on the same account showed both:

  - It missed the money. Compute Savings Plans cover Fargate and Lambda as
    well as EC2, and the account in question runs almost everything on
    Fargate. A rule keyed to BoxUsage found nothing on $475/month of covered
    compute.

  - The 20% was invented. AWS's own recommendation for that account is 13.1%
    over one year — so the heuristic overstated a one-year plan by half, on a
    product whose entire claim is that it does not overstate.

AWS computes this from the account's actual hourly usage over a lookback
window and will tell you if you ask. There is no reason to guess, and guessing
is worse than useless here: a savings number that cannot be reproduced is the
thing that makes a whole report untrustworthy.

One year, no upfront, is what gets quoted. Three years saves far more and is
reported as context, but it is a three-year commitment on an account whose
shape a year from now nobody knows, and quoting the larger number as the
headline would be selling rather than advising.
"""

from __future__ import annotations

from dataclasses import dataclass

from cloudlens.analyze.findings import Confidence, Finding, Risk, WasteClass

# Below this the commitment is not worth the paperwork or the lock-in.
MIN_MONTHLY_SAVING = 1.0


@dataclass(frozen=True)
class Recommendation:
    term: str
    hourly_commitment: float
    monthly_saving: float
    saving_percent: float

    @property
    def years(self) -> str:
        return "one year" if self.term == "ONE_YEAR" else "three years"


def fetch(
    *, profile: str | None = None, region: str = "us-east-1"
) -> list[Recommendation]:
    """Ask AWS what it would recommend committing to.

    Returns an empty list when the permission is absent or the account has too
    little steady usage to recommend anything — both of which are answers, and
    neither of which we improve on by substituting arithmetic of our own.
    """
    import boto3

    try:
        session = boto3.Session(profile_name=profile) if profile else boto3.Session()
        client = session.client("ce", region_name=region)
    except Exception:
        return []

    out: list[Recommendation] = []
    for term in ("ONE_YEAR", "THREE_YEARS"):
        try:
            response = client.get_savings_plans_purchase_recommendation(
                SavingsPlansType="COMPUTE_SP",
                TermInYears=term,
                PaymentOption="NO_UPFRONT",
                LookbackPeriodInDays="SIXTY_DAYS",
            )
        except Exception:
            continue

        summary = (
            response.get("SavingsPlansPurchaseRecommendation", {})
            .get("SavingsPlansPurchaseRecommendationSummary", {})
        )
        saving = _number(summary.get("EstimatedMonthlySavingsAmount"))
        if saving < MIN_MONTHLY_SAVING:
            continue

        out.append(
            Recommendation(
                term=term,
                hourly_commitment=_number(summary.get("HourlyCommitmentToPurchase")),
                monthly_saving=saving,
                saving_percent=_number(summary.get("EstimatedSavingsPercentage")),
            )
        )
    return out


def _number(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def analyse(recommendations: list[Recommendation]) -> list[Finding]:
    """One finding, because one plan gets bought."""
    by_term = {r.term: r for r in recommendations}
    headline = by_term.get("ONE_YEAR") or by_term.get("THREE_YEARS")
    if headline is None:
        return []

    evidence = [
        f"AWS recommends committing ${headline.hourly_commitment:.4f}/hour "
        f"over {headline.years}, saving ${headline.monthly_saving:,.2f}/month "
        f"({headline.saving_percent:.1f}%)",
        "Computed by AWS from this account's own hourly usage over the last 60 "
        "days — not a percentage we applied to your bill",
        "A Compute Savings Plan covers EC2, Fargate and Lambda together, and "
        "follows you across instance family, size and region",
    ]

    longer = by_term.get("THREE_YEARS")
    if longer is not None and headline.term == "ONE_YEAR":
        evidence.append(
            f"Three years would save ${longer.monthly_saving:,.2f}/month "
            f"({longer.saving_percent:.1f}%) for ${longer.hourly_commitment:.4f}/hour. "
            "Quoted here rather than headlined: it is triple the lock-in, and "
            "the one-year figure is the one you can commit to without "
            "predicting the account three years out"
        )

    return [
        Finding(
            id="savings-plan-001",
            rule_id="no-savings-plan-commitment",
            title="No Savings Plan on compute that runs continuously",
            waste_class=WasteClass.PRICE,
            monthly_saving=headline.monthly_saving,
            # AWS measured this against real usage. Everything downstream that
            # separates measured from estimated depends on the distinction
            # being honest, and this is the rare case where it is earned.
            confidence=Confidence.MEASURED,
            risk=Risk.MEDIUM,
            evidence=evidence,
            fix=(
                f"Buy a Compute Savings Plan at "
                f"${headline.hourly_commitment:.4f}/hour, {headline.years}, no "
                "upfront. AWS sized this to the usage that persisted across the "
                "whole lookback window, so it is already the floor rather than "
                "the average."
            ),
            blast_radius=(
                "Nothing running changes. The commitment is financial: you owe "
                "the hourly amount for the whole term whether or not you use it."
            ),
            rollback=(
                "There is none. Savings Plans cannot be cancelled, resized or "
                "sold, which is why the one-year term is the one quoted."
            ),
            failure_statement=(
                "AWS sized this from the last 60 days. If the account is about "
                "to shrink — a migration off AWS, a workload ending, a project "
                "winding down — the commitment becomes a bill for capacity you "
                "no longer run. Compute plans do follow you across family, size "
                "and region, so only leaving EC2, Fargate and Lambda entirely "
                "strands them."
            ),
            resource_id="account-wide",
            lens="AWS Well-Architected Framework",
            best_practice="COST07-BP01",
            detail={
                "term": headline.term,
                "hourly_commitment": headline.hourly_commitment,
                "saving_percent": headline.saving_percent,
            },
        )
    ]
