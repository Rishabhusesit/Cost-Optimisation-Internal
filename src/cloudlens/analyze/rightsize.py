"""Instances larger than the work they do.

EC2 `BoxUsage` was the largest unexamined category on every account this was
tested against — 99.3% of one bill, about $550/month across the fleet — and
nothing looked at it.

The reason it stayed unexamined is that the obvious version of this rule is
dangerous. Average CPU across these accounts runs between 0.1% and 3.2%, which
reads as "everything is oversized". The maximums tell a different story: 61.7%,
69.2%, 67.4%. A rule built on averages would recommend halving a database that
peaks at 67%, and the result is a machine that falls over under the load it was
sized for.

So this uses the maximum, and demands room to spare. One size down doubles
utilisation — a peak of 20% becomes 40%, which leaves headroom; a peak of 45%
becomes 90%, which does not. On the accounts above that difference is the
difference between flagging one genuinely idle web server and flagging nine
instances, eight of them wrongly.

Sizes within an EC2 family are priced linearly — t2.large is exactly twice
t2.medium — so one step down is exactly half, and the saving needs no price
list to compute.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from cloudlens.analyze.findings import Confidence, Finding, Risk, WasteClass

WINDOW_DAYS = 30

# Peak CPU below this leaves room to halve the instance and still sit under
# half load. Deliberately strict: the cost of being wrong is a starved
# production machine, and the cost of being conservative is a smaller report.
MAX_CPU_TO_HALVE = 20.0

# One step down doubles utilisation, so this is the ceiling that implies.
IMPLIED_AFTER = MAX_CPU_TO_HALVE * 2

# Ordered smallest first. One step down is the neighbour to the left.
SIZE_LADDER = (
    "nano", "micro", "small", "medium", "large",
    "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge", "24xlarge",
)


@dataclass(frozen=True)
class Oversized:
    instance: str
    name: str
    instance_type: str
    smaller_type: str
    region: str
    peak_cpu: float
    average_cpu: float


def one_step_down(instance_type: str) -> str | None:
    """The next size down in the same family, or None if already smallest."""
    family, _, size = instance_type.partition(".")
    if not size or size not in SIZE_LADDER:
        return None
    index = SIZE_LADDER.index(size)
    return f"{family}.{SIZE_LADDER[index - 1]}" if index > 0 else None


def probe(
    *, profile: str | None = None, regions: tuple[str, ...] = ()
) -> list[Oversized]:
    """Running instances whose peak load leaves room to halve them."""
    import boto3

    out: list[Oversized] = []
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=WINDOW_DAYS)

    for region in regions or ("us-east-1",):
        try:
            session = (
                boto3.Session(profile_name=profile) if profile else boto3.Session()
            )
            ec2 = session.client("ec2", region_name=region)
            cw = session.client("cloudwatch", region_name=region)
            pages = ec2.get_paginator("describe_instances").paginate(
                Filters=[{"Name": "instance-state-name", "Values": ["running"]}]
            )
        except Exception:
            continue

        for page in pages:
            for reservation in page.get("Reservations", []):
                for instance in reservation.get("Instances", []):
                    found = _consider(cw, instance, region, start, end)
                    if found:
                        out.append(found)
    return out


def _consider(cw, instance, region, start, end) -> Oversized | None:
    instance_type = instance.get("InstanceType", "")
    smaller = one_step_down(instance_type)
    if not smaller:
        return None

    try:
        points = cw.get_metric_statistics(
            Namespace="AWS/EC2", MetricName="CPUUtilization",
            Dimensions=[{"Name": "InstanceId", "Value": instance["InstanceId"]}],
            StartTime=start, EndTime=end, Period=86400,
            Statistics=["Average", "Maximum"],
        ).get("Datapoints", [])
    except Exception:
        return None

    # No datapoints means we cannot see this instance, which is not the same
    # as seeing that it is idle. Recommending a resize on no evidence is how a
    # tool ends up shrinking something it never measured.
    if not points:
        return None

    peak = max(point["Maximum"] for point in points)
    if peak >= MAX_CPU_TO_HALVE:
        return None

    return Oversized(
        instance=instance["InstanceId"],
        name=next(
            (t["Value"] for t in instance.get("Tags", []) if t["Key"] == "Name"),
            instance["InstanceId"],
        ),
        instance_type=instance_type,
        smaller_type=smaller,
        region=region,
        peak_cpu=peak,
        average_cpu=sum(p["Average"] for p in points) / len(points),
    )


def analyse(store, oversized: list[Oversized], *, months: int = 1) -> list[Finding]:
    """Half the instance's own cost, from what the bill actually charged."""
    from cloudlens.model import shape as shape_model

    # Instances of the same type share one bill line, so the line has to be
    # divided by how many there are before half of it is claimed for one.
    population: dict[tuple[str, str], int] = {}
    for item in oversized:
        key = (item.region, f"BoxUsage:{item.instance_type}")
        population[key] = population.get(key, 0) + 1

    findings = []
    for index, item in enumerate(oversized, start=1):
        fragment = f"BoxUsage:{item.instance_type}"
        priced = shape_model.price(
            store,
            shape_model.Shape(
                resource=item.instance, service="Amazon Elastic Compute Cloud",
                usage_type_fragment=fragment, region=item.region,
            ),
            sharing=population.get((item.region, fragment), 1),
            months=months,
        )
        if priced is None:
            continue
        cost, basis = priced

        findings.append(
            Finding(
                id=f"oversized-{index:03d}",
                rule_id="instance-larger-than-its-work",
                title=f"{item.name} is a {item.instance_type} doing "
                      f"{item.peak_cpu:.0f}% of one at peak",
                waste_class=WasteClass.SIZE,
                # Halving the size halves the price: sizes within a family are
                # priced linearly, so this needs no price list.
                monthly_saving=cost / 2,
                confidence=Confidence.DERIVED,
                risk=Risk.MEDIUM,
                evidence=[
                    f"CPU over {WINDOW_DAYS} days: {item.peak_cpu:.1f}% at peak, "
                    f"{item.average_cpu:.1f}% on average, in {item.region}",
                    f"${cost:,.2f}/month — {basis}",
                    f"On a {item.smaller_type} that peak becomes about "
                    f"{item.peak_cpu * 2:.0f}%, still under {IMPLIED_AFTER:.0f}%",
                    "Measured on peak rather than average on purpose: average "
                    "CPU on these instances runs near zero while peaks reach "
                    "60-70%, and sizing to the average starves the machine at "
                    "the moment it is actually needed",
                ],
                fix=(
                    f"Resize {item.instance} from {item.instance_type} to "
                    f"{item.smaller_type}. It needs a stop and start, so it is a "
                    "short outage rather than a live change."
                ),
                blast_radius=(
                    "The instance stops and restarts. Anything holding a session "
                    "to it drops, and an instance-store volume does not survive "
                    "the stop."
                ),
                rollback="Stop it and set the type back. Same short outage.",
                failure_statement=(
                    "Thirty days of CPU is not the whole story. A month-end "
                    "close, a seasonal peak or an annual job can need every bit "
                    "of the current size and never appear in the window. CPU "
                    "also says nothing about memory or network, either of which "
                    "may be the real constraint — and on a burstable T instance "
                    "a smaller size accrues CPU credits more slowly, so the "
                    "ceiling falls further than the size alone suggests."
                ),
                resource_id=item.instance,
                region=item.region,
                lens="AWS Well-Architected Framework",
                best_practice="COST06-BP02",
                detail={
                    "from": item.instance_type,
                    "to": item.smaller_type,
                    "peak_cpu": item.peak_cpu,
                },
            )
        )
    return findings
