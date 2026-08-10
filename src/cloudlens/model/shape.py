"""What a resource is, so an idle one can be priced.

The gap this closes was not detection. On a real account the dormancy probe
correctly identified an RDS instance with zero connections over thirty days —
and then reported it in a footnote as "could not be priced", because Cost
Explorer gives no per-resource cost and no billing export existed. A competing
report on the same account put $61.32/month against that exact instance and
led with it.

Finding something and being unable to say what it costs is, to the person
reading, indistinguishable from not finding it.

The bill knows the rate for `Multi-AZUsage:db.t4g.small`. It does not know
which instance is that shape. The service API knows the shape and not the
price. Neither is enough alone; together they are exact — and better than the
list-price arithmetic the competing report used, because the rate comes from
what this account actually pays.
"""

from __future__ import annotations

from dataclasses import dataclass

# A month, for turning an hourly rate into the figure a person budgets with.
HOURS_PER_MONTH = 730.0


@dataclass(frozen=True)
class Shape:
    """A resource's billing shape: enough to find its rate on the bill."""

    resource: str
    service: str
    usage_type_fragment: str
    region: str
    detail: str = ""


def describe(
    resources: list[str], *, profile: str | None = None, regions: tuple[str, ...] = ()
) -> tuple[dict[str, Shape], dict[str, int]]:
    """Ask the service APIs what these resources are.

    Returns the shapes of the resources asked about, and separately how many
    resources in the account carry each shape.

    The population matters because a bill line is per usage type, not per
    resource: two Multi-AZ db.t4g.small instances share one line. Counting
    only the idle ones would charge a whole line to one of them and report a
    saving twice what stopping it recovers.

    Read calls only. Anything that fails is simply absent; a resource we
    cannot describe stays unpriced rather than guessed at.
    """
    wanted = set(resources)
    if not wanted:
        return {}, {}

    everything: dict[str, Shape] = {}
    for region in regions or ("us-east-1",):
        for probe in (_rds, _ec2):
            try:
                for name, found in probe(profile, region).items():
                    everything.setdefault(name, found)
            except Exception:
                # No permission for this service in this region. Other probes
                # and other regions may still answer.
                continue

    # Keyed by region as well as shape, for the same reason: two db.t4g.small
    # instances in different regions do not share a bill line.
    population: dict[tuple[str, str], int] = {}
    for found in everything.values():
        key = (found.region, found.usage_type_fragment)
        population[key] = population.get(key, 0) + 1

    return (
        {name: s for name, s in everything.items() if name in wanted},
        population,
    )


def _rds(profile: str | None, region: str) -> dict[str, Shape]:
    import boto3

    session = boto3.Session(profile_name=profile) if profile else boto3.Session()
    client = session.client("rds", region_name=region)

    out: dict[str, Shape] = {}
    for db in client.describe_db_instances().get("DBInstances", []):
        klass = db.get("DBInstanceClass", "")
        if not klass:
            continue
        # Multi-AZ bills as a different usage type at roughly twice the rate,
        # so treating it as single-AZ would halve the figure.
        kind = "Multi-AZUsage" if db.get("MultiAZ") else "InstanceUsage"
        out[db["DBInstanceIdentifier"]] = Shape(
            resource=db["DBInstanceIdentifier"],
            service="Amazon Relational Database Service",
            usage_type_fragment=f"{kind}:{klass}",
            region=region,
            detail=f"{klass}, {db.get('Engine', 'unknown engine')}"
            + (", Multi-AZ" if db.get("MultiAZ") else ""),
        )
    return out


def _ec2(profile: str | None, region: str) -> dict[str, Shape]:
    import boto3

    session = boto3.Session(profile_name=profile) if profile else boto3.Session()
    client = session.client("ec2", region_name=region)

    out: dict[str, Shape] = {}
    for page in client.get_paginator("describe_instances").paginate():
        for reservation in page.get("Reservations", []):
            for instance in reservation.get("Instances", []):
                kind = instance.get("InstanceType", "")
                state = instance.get("State", {}).get("Name", "")
                if not kind or state == "terminated":
                    continue
                out[instance["InstanceId"]] = Shape(
                    resource=instance["InstanceId"],
                    service="Amazon Elastic Compute Cloud - Compute",
                    usage_type_fragment=f"BoxUsage:{kind}",
                    region=region,
                    detail=f"{kind}, {state}",
                )
    return out


def price(
    store, shape: Shape, *, sharing: int = 1, months: int = 1
) -> tuple[float, str] | None:
    """What this resource actually costs a month, from what was actually billed.

    Not rate x 730. A competing report priced an idle RDS instance at $61.32
    by assuming a full month at list price, and that figure was larger than
    the account's entire RDS bill in two of the three months it covered — the
    instances had run about 121 hours a month, not 730. Stopping something
    cannot save more than it costs.

    So this divides the billed cost for the shape by how many resources share
    it, over the periods observed. It answers "what did this actually cost"
    rather than "what would it cost if it ran all month", and only the first
    of those is a saving.

    Returns None when the bill carries no matching line. That is the honest
    answer, and the reason there is no fallback to public pricing: AWS
    documents the Price List API as "for informational purposes only", and on
    a discounted account it overstates every time.
    """
    from cloudlens.ingest.cur import LINES

    # Scoped to the resource's own region. A usage type carries a regional
    # prefix (APS3-, USE1-), so matching the fragment alone sums an instance
    # class across every region an account runs in — right on a single-region
    # account and wrong everywhere else. NULL region is tolerated because some
    # bill rows carry no region at all.
    rows = store.rows(
        f"""
        SELECT SUM(net_amortized_cost), SUM(usage_amount)
        FROM {LINES}
        WHERE usage_type LIKE ?
          AND usage_amount > 0
          AND (region = ? OR region IS NULL OR region = '')
        """,
        [f"%{shape.usage_type_fragment}%", shape.region],
    )
    if not rows:
        return None

    cost, hours = rows[0]
    if not cost or not hours or hours <= 0:
        return None

    per_month = float(cost) / max(months, 1) / max(sharing, 1)
    hourly = float(cost) / float(hours)
    observed = float(hours) / max(months, 1) / max(sharing, 1)

    detail = (
        f"${hourly:.4f}/hour for {shape.usage_type_fragment} at this account's "
        f"own rate, over {observed:,.0f} billed hours a month"
    )
    if sharing > 1:
        detail += f" (shared across {sharing} resources of this shape)"
    if observed < HOURS_PER_MONTH * 0.9:
        detail += (
            " — priced on hours actually billed, not on a full month, because "
            "stopping something cannot save more than it cost"
        )
    return per_month, detail
