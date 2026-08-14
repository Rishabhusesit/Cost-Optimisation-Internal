"""Network plumbing billed by the hour whether or not anything flows through it.

NAT gateways and load balancers are the two things on an AWS bill that charge
for existing rather than for working, cost real money doing it, and leave no
trace in the bill when idle. A NAT gateway is about $33/month before it moves
a single byte; a load balancer is about $16. Neither appears wasteful in the
billing data, because a busy one and a dead one produce the same hourly line.

They are invisible to every bill-only rule for that reason, and they were the
largest unexamined items across the accounts this was tested on — $177/month
of NAT on one account, $67/month of load balancers on another. On the first,
one of the two NAT gateways moved 0.00 GB in thirty days.

The check is per resource. A service-level total answers "is anything using
NAT", which is the wrong question when the answer is "yes, one of them".
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from cloudlens.analyze.findings import Confidence, Finding, Risk, WasteClass

WINDOW_DAYS = 30

# Below this a resource is doing nothing meaningful. Not zero: a NAT gateway
# carries background chatter — DNS, health checks, agent heartbeats — and a
# load balancer answers health checks with nobody using it.
NAT_IDLE_GB = 1.0
LB_IDLE_REQUESTS = 100.0


@dataclass(frozen=True)
class Idle:
    kind: str            # "NAT gateway" or "load balancer"
    resource: str
    region: str
    measured: float
    unit: str
    usage_type_fragment: str
    population: int


def probe(*, profile: str | None = None, regions: tuple[str, ...] = ()) -> list[Idle]:
    """Find NAT gateways and load balancers nothing is flowing through."""
    import boto3

    out: list[Idle] = []
    for region in regions or ("us-east-1",):
        try:
            session = (
                boto3.Session(profile_name=profile) if profile else boto3.Session()
            )
            cw = session.client("cloudwatch", region_name=region)
        except Exception:
            continue

        out.extend(_nat_gateways(session, cw, region))
        out.extend(_load_balancers(session, cw, region))
        out.extend(_dynamodb_tables(session, cw, region))
    return out


def _window() -> tuple[datetime, datetime]:
    end = datetime.now(timezone.utc)
    return end - timedelta(days=WINDOW_DAYS), end


def _total(cw, namespace: str, metric: str, dimension: str, value: str) -> float | None:
    """Sum a metric over the window, or None if we genuinely cannot see.

    None and zero are different answers, and conflating them is how a tool
    ends up recommending the deletion of something it simply could not
    observe. But the reverse mistake is just as real: CloudWatch does not
    publish a series that has never had a datapoint, so a load balancer that
    has never carried a flow has no ActiveFlowCount at all.

    Reading that as "cannot see" hides exactly the resource being looked for.
    One real NLB emitted 49 other metrics and not that one — plainly alive,
    plainly observed, and carrying nothing.

    So: no series for this metric, but other series for this resource, means
    zero. No series at all means we cannot see, and we say so.
    """
    start, end = _window()
    try:
        if not cw.list_metrics(
            Namespace=namespace, MetricName=metric,
            Dimensions=[{"Name": dimension, "Value": value}],
        ).get("Metrics"):
            observed = cw.list_metrics(
                Namespace=namespace,
                Dimensions=[{"Name": dimension, "Value": value}],
            ).get("Metrics")
            return 0.0 if observed else None
        response = cw.get_metric_statistics(
            Namespace=namespace, MetricName=metric,
            Dimensions=[{"Name": dimension, "Value": value}],
            StartTime=start, EndTime=end,
            Period=WINDOW_DAYS * 86400, Statistics=["Sum"],
        )
    except Exception:
        return None
    return sum(point.get("Sum", 0.0) for point in response.get("Datapoints", []))


def _nat_gateways(session, cw, region: str) -> list[Idle]:
    try:
        gateways = [
            nat for nat in session.client("ec2", region_name=region)
            .describe_nat_gateways().get("NatGateways", [])
            if nat.get("State") == "available"
        ]
    except Exception:
        return []

    found = []
    for nat in gateways:
        moved = _total(
            cw, "AWS/NATGateway", "BytesOutToDestination",
            "NatGatewayId", nat["NatGatewayId"],
        )
        if moved is None:
            continue
        gb = moved / 1e9
        if gb < NAT_IDLE_GB:
            found.append(
                Idle(
                    kind="NAT gateway", resource=nat["NatGatewayId"], region=region,
                    measured=gb, unit="GB out",
                    usage_type_fragment="NatGateway-Hours",
                    population=len(gateways),
                )
            )
    return found


def _load_balancers(session, cw, region: str) -> list[Idle]:
    try:
        balancers = (
            session.client("elbv2", region_name=region)
            .describe_load_balancers().get("LoadBalancers", [])
        )
    except Exception:
        return []

    found = []
    for lb in balancers:
        application = lb.get("Type") == "application"
        namespace = "AWS/ApplicationELB" if application else "AWS/NetworkELB"
        metric = "RequestCount" if application else "ActiveFlowCount"
        dimension = lb["LoadBalancerArn"].split("loadbalancer/")[-1]

        served = _total(cw, namespace, metric, "LoadBalancer", dimension)
        if served is None or served >= LB_IDLE_REQUESTS:
            continue
        found.append(
            Idle(
                kind="load balancer", resource=lb["LoadBalancerName"], region=region,
                measured=served,
                unit="requests" if application else "active flows",
                usage_type_fragment="LoadBalancerUsage",
                population=len(balancers),
            )
        )
    return found


def _dynamodb_tables(session, cw, region: str) -> list[Idle]:
    """Provisioned tables nothing reads or writes.

    Provisioned throughput bills by the hour for capacity reserved whether or
    not a request arrives; on-demand tables bill per request and cannot be
    idle in this sense, so they are skipped rather than flagged.

    Per table, because the service total is the wrong question. On a real
    account the service-level check reported DynamoDB active on 493,932 read
    units and so found nothing — while all five provisioned tables sat at zero
    and the traffic belonged to a different, on-demand table in another
    region. The active table was not the one costing money.
    """
    try:
        ddb = session.client("dynamodb", region_name=region)
        names = [
            name for page in ddb.get_paginator("list_tables").paginate()
            for name in page.get("TableNames", [])
        ]
    except Exception:
        return []

    found = []
    for name in names:
        try:
            table = ddb.describe_table(TableName=name)["Table"]
        except Exception:
            continue

        throughput = table.get("ProvisionedThroughput") or {}
        reserved = (
            throughput.get("ReadCapacityUnits", 0)
            + throughput.get("WriteCapacityUnits", 0)
        )
        if reserved <= 0:
            continue  # on-demand: billed per request, never idle capacity

        used = 0.0
        seen = False
        for metric in ("ConsumedReadCapacityUnits", "ConsumedWriteCapacityUnits"):
            total = _total(cw, "AWS/DynamoDB", metric, "TableName", name)
            if total is not None:
                seen = True
                used += total
        if not seen or used > 0:
            continue

        found.append(
            Idle(
                kind="DynamoDB table", resource=name, region=region,
                measured=0.0, unit="capacity units consumed",
                usage_type_fragment="CapacityUnit-Hrs",
                population=len([n for n in names]),
            )
        )
    return found


def analyse(store, idle: list[Idle], *, months: int = 1) -> list[Finding]:
    """Price each idle resource against what its shape actually cost."""
    from cloudlens.model import shape as shape_model

    findings = []
    for index, item in enumerate(idle, start=1):
        priced = shape_model.price(
            store,
            shape_model.Shape(
                resource=item.resource, service=item.kind,
                usage_type_fragment=item.usage_type_fragment, region=item.region,
            ),
            sharing=item.population,
            months=months,
        )
        if priced is None:
            continue
        cost, basis = priced

        findings.append(
            Finding(
                id=f"idle-infra-{index:03d}",
                rule_id="idle-network-infrastructure",
                title=f"{item.kind} {item.resource} is billed hourly and carries no traffic",
                waste_class=WasteClass.IDLE,
                monthly_saving=cost,
                confidence=Confidence.MEASURED,
                risk=Risk.MEDIUM,
                evidence=[
                    f"{item.measured:,.2f} {item.unit} over {WINDOW_DAYS} days "
                    f"in {item.region}",
                    f"${cost:,.2f}/month — {basis}",
                    f"A {item.kind} bills by the hour whether or not anything "
                    "flows through it, so an idle one and a busy one produce "
                    "the same line on the bill",
                ],
                fix=(
                    f"Confirm nothing routes through {item.resource}, then delete "
                    "it. Check the route tables, not just the traffic — something "
                    "may be pointed at it and simply not sending yet."
                ),
                blast_radius=(
                    "Anything whose route depends on it loses outbound "
                    "connectivity, and that failure is a timeout rather than a "
                    "clear error."
                ),
                rollback=(
                    "Recreate it and repoint the route table. A new NAT gateway "
                    "takes a different public IP, so anything allow-listing the "
                    "old one has to be updated."
                ),
                failure_statement=(
                    "Near-zero traffic over a month is strong evidence and not "
                    "proof. A failover path, a disaster-recovery route, or "
                    "something behind a feature flag that has not shipped all "
                    "look identical from here — they exist precisely so they "
                    "carry no traffic until the day they must."
                ),
                resource_id=item.resource,
                region=item.region,
                lens="AWS Well-Architected Framework",
                best_practice="COST04-BP03",
                detail={"measured": item.measured, "unit": item.unit},
            )
        )
    return findings
