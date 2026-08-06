"""Free Tier allowances.

Without this, a bill reads wrong in two directions.

Small charges look like noise. A $4/month DynamoDB line is beneath anyone's
attention — until you know the free allowance is 25 capacity units, the table is
provisioned at 31, and dropping six units makes the whole line disappear. The
saving is 100% of the charge, from changing one number.

And large charges look stable when they are not. Usage sitting inside a
*12-month* allowance costs nothing today and everything on the anniversary of
the account. That is a forecastable cliff, and a cost report that does not
mention it is describing a bill that is about to stop being true.

Both need the allowance, which is not in the bill. It comes from the Free Tier
API, which is free to call and needs only `freetier:GetFreeTierUsage`.
"""

from __future__ import annotations

from dataclasses import dataclass

# AWS reports these two kinds. "12 Months Free" is the one that expires.
ALWAYS_FREE = "Always Free"
TWELVE_MONTHS = "12 Months Free"

# Usage above this fraction of an allowance is worth flagging even when it has
# not yet spilled over, because next month probably will.
APPROACHING = 0.80


@dataclass(frozen=True)
class Allowance:
    service: str
    usage_type: str
    limit: float
    used: float
    unit: str
    kind: str          # ALWAYS_FREE | TWELVE_MONTHS
    region: str | None = None

    @property
    def fraction_used(self) -> float:
        return self.used / self.limit if self.limit else 0.0

    @property
    def exceeded(self) -> bool:
        return self.used > self.limit

    @property
    def approaching(self) -> bool:
        return not self.exceeded and self.fraction_used >= APPROACHING

    @property
    def expires(self) -> bool:
        """Whether this allowance disappears on the account's anniversary."""
        return self.kind == TWELVE_MONTHS

    def describe(self) -> str:
        return (
            f"{self.service} {self.usage_type}: {self.used:,.1f} of "
            f"{self.limit:,.0f} {self.unit} ({self.fraction_used * 100:.0f}%)"
        )


def fetch(*, profile: str | None = None, region: str = "us-east-1") -> list[Allowance]:
    """Pull current allowances. Returns [] if the API is unavailable.

    Free Tier data is a bonus, not a dependency — an account without the
    permission still gets a full report, just without this context.
    """
    import boto3

    allowances: list[Allowance] = []
    token = None
    try:
        # Client construction is inside the try on purpose: missing credentials
        # and an unavailable region both fail here rather than at call time, and
        # this collector must never be the reason a report does not run.
        session = boto3.Session(profile_name=profile) if profile else boto3.Session()
        client = session.client("freetier", region_name=region)

        while True:
            kwargs = {"maxResults": 100}
            if token:
                kwargs["nextToken"] = token
            response = client.get_free_tier_usage(**kwargs)

            for item in response.get("freeTierUsages", []):
                limit = _number(item.get("limit"))
                if limit <= 0:
                    continue
                allowances.append(
                    Allowance(
                        service=item.get("service", ""),
                        usage_type=item.get("usageType", ""),
                        limit=limit,
                        used=_number(item.get("actualUsageAmount")),
                        unit=item.get("unit", ""),
                        kind=item.get("freeTierType", ""),
                        region=item.get("region"),
                    )
                )

            token = response.get("nextToken")
            if not token:
                break
    except Exception:
        return []

    return sorted(allowances, key=lambda a: a.fraction_used, reverse=True)


def _number(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def expiring_soon(allowances: list[Allowance]) -> list[Allowance]:
    """Allowances that vanish on the account's anniversary."""
    return [a for a in allowances if a.expires]


def summarise(allowances: list[Allowance]) -> dict:
    return {
        "total": len(allowances),
        "always_free": sum(1 for a in allowances if a.kind == ALWAYS_FREE),
        "twelve_months": sum(1 for a in allowances if a.expires),
        "exceeded": sum(1 for a in allowances if a.exceeded),
        "approaching": sum(1 for a in allowances if a.approaching),
    }
