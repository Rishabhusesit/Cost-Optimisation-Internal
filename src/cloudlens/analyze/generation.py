"""Two things that cost money for no reason anyone chose.

Snapshots whose volume is gone. AWS never removes a snapshot when its source
volume is deleted, so every terminated instance can leave one behind forever.
On a real account, 4 of 43 snapshots held 200 GB against volumes that no
longer exist — most of that account's entire snapshot bill.

Instances on a superseded generation. t3 is both cheaper and faster than t2,
m5 than m4, c5 than c4: AWS prices each new generation below the one it
replaces to move people off old hardware. Staying on the old one is paying
more for less, and unlike a Graviton move it needs no rebuild — same
architecture, same image, a stop and start.

Neither is a judgement call about whether a workload is needed. Both are the
same workload, bought worse.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from cloudlens.analyze.findings import Confidence, Finding, Risk, WasteClass

# A snapshot younger than this may be the deliberate archive of a volume that
# was deleted on purpose last week. Old ones rarely are.
MIN_AGE_DAYS = 30

# AWS prices each generation below the one it supersedes. The exact gap varies
# by family and region; 10% is at the low end of every pair below, because
# overstating is the failure that discredits a report.
GENERATION_DISCOUNT = 0.10

# Superseded family -> its direct replacement. Same architecture in every
# case, so the image and the software stack do not change.
SUPERSEDED = {
    "t2": "t3", "t1": "t3",
    "m3": "m5", "m4": "m5",
    "c3": "c5", "c4": "c5",
    "r3": "r5", "r4": "r5",
    "i2": "i3",
}


@dataclass(frozen=True)
class OrphanSnapshot:
    region: str
    gigabytes: int
    count: int
    oldest_days: int


@dataclass(frozen=True)
class OldGeneration:
    instance: str
    name: str
    instance_type: str
    replacement: str
    region: str


def probe_snapshots(
    *, profile: str | None = None, regions: tuple[str, ...] = ()
) -> list[OrphanSnapshot]:
    """Snapshots pointing at volumes that no longer exist."""
    import boto3

    out = []
    cutoff = datetime.now(timezone.utc) - timedelta(days=MIN_AGE_DAYS)

    for region in regions or ("us-east-1",):
        try:
            session = (
                boto3.Session(profile_name=profile) if profile else boto3.Session()
            )
            ec2 = session.client("ec2", region_name=region)
            volumes = {
                volume["VolumeId"]
                for page in ec2.get_paginator("describe_volumes").paginate()
                for volume in page.get("Volumes", [])
            }
            snapshots = [
                snapshot
                for page in ec2.get_paginator("describe_snapshots").paginate(
                    OwnerIds=["self"]
                )
                for snapshot in page.get("Snapshots", [])
            ]
        except Exception:
            continue

        orphans = [
            snapshot for snapshot in snapshots
            if snapshot.get("VolumeId")
            and snapshot["VolumeId"] not in volumes
            and snapshot.get("StartTime")
            and snapshot["StartTime"] < cutoff
        ]
        if not orphans:
            continue

        oldest = min(snapshot["StartTime"] for snapshot in orphans)
        out.append(
            OrphanSnapshot(
                region=region,
                gigabytes=sum(s.get("VolumeSize", 0) for s in orphans),
                count=len(orphans),
                oldest_days=(datetime.now(timezone.utc) - oldest).days,
            )
        )
    return out


def probe_generation(
    *, profile: str | None = None, regions: tuple[str, ...] = ()
) -> list[OldGeneration]:
    """Running instances on a family AWS has superseded."""
    import boto3

    out = []
    for region in regions or ("us-east-1",):
        try:
            session = (
                boto3.Session(profile_name=profile) if profile else boto3.Session()
            )
            ec2 = session.client("ec2", region_name=region)
            pages = ec2.get_paginator("describe_instances").paginate(
                Filters=[{"Name": "instance-state-name", "Values": ["running"]}]
            )
        except Exception:
            continue

        for page in pages:
            for reservation in page.get("Reservations", []):
                for instance in reservation.get("Instances", []):
                    kind = instance.get("InstanceType", "")
                    family, _, size = kind.partition(".")
                    newer = SUPERSEDED.get(family)
                    if not newer or not size:
                        continue
                    out.append(
                        OldGeneration(
                            instance=instance["InstanceId"],
                            name=next(
                                (t["Value"] for t in instance.get("Tags", [])
                                 if t["Key"] == "Name"),
                                instance["InstanceId"],
                            ),
                            instance_type=kind,
                            replacement=f"{newer}.{size}",
                            region=region,
                        )
                    )
    return out


def analyse(
    store,
    snapshots: list[OrphanSnapshot],
    generations: list[OldGeneration],
    *,
    months: int = 1,
) -> list[Finding]:
    from cloudlens.model import shape as shape_model

    findings: list[Finding] = []

    for index, item in enumerate(snapshots, start=1):
        priced = shape_model.price(
            store,
            shape_model.Shape(
                resource=f"snapshots:{item.region}", service="Amazon EC2",
                usage_type_fragment="EBS:SnapshotUsage", region=item.region,
            ),
            months=months,
        )
        if priced is None:
            continue
        # price() returns the whole line; charge only the orphaned share of it.
        from cloudlens.ingest.cur import LINES

        rows = store.rows(
            f"SELECT SUM(usage_amount) FROM {LINES} "
            "WHERE usage_type LIKE '%EBS:SnapshotUsage%' AND usage_amount > 0"
        )
        billed_gb = float(rows[0][0] or 0.0) / max(months, 1) if rows else 0.0
        if billed_gb <= 0:
            continue
        share = min(item.gigabytes / billed_gb, 1.0)
        saving = priced[0] * share
        if saving < 0.25:
            continue

        findings.append(
            Finding(
                id=f"orphan-snapshot-{index:03d}",
                rule_id="snapshots-of-deleted-volumes",
                title="Snapshots kept for volumes that no longer exist",
                waste_class=WasteClass.ORPHANED,
                monthly_saving=saving,
                confidence=Confidence.MEASURED,
                risk=Risk.MEDIUM,
                evidence=[
                    f"{item.count} snapshot(s) totalling {item.gigabytes} GB in "
                    f"{item.region} reference volumes that have been deleted; "
                    f"the oldest is {item.oldest_days} days old",
                    f"${saving:,.2f}/month — {share * 100:.0f}% of this "
                    "account's snapshot storage, at its own rate",
                    "AWS never removes a snapshot when its source volume goes, "
                    "so every terminated instance can leave one behind forever",
                ],
                fix=(
                    "Check what each one was for, then delete the ones nothing "
                    "needs. Snapshots are incremental, so reclaimed space is "
                    "less than the sum of their sizes where they share blocks."
                ),
                blast_radius=(
                    "The data goes. A snapshot of a deleted volume may be the "
                    "only copy left of whatever was on it."
                ),
                rollback=(
                    "There is none. Deleting a snapshot is permanent, which is "
                    "why this is a review rather than a cleanup script."
                ),
                failure_statement=(
                    "An orphaned snapshot is often exactly the backup someone "
                    "meant to keep — the volume was deleted precisely because "
                    "the snapshot existed. Retention policy, compliance holds "
                    "and pre-migration archives all look like this from here. "
                    "Confirm before deleting anything."
                ),
                resource_id=f"snapshots:{item.region}",
                region=item.region,
                lens="AWS Well-Architected Framework",
                best_practice="COST04-BP05",
                detail={"count": item.count, "gigabytes": item.gigabytes},
            )
        )

    population: dict[tuple[str, str], int] = {}
    for item in generations:
        key = (item.region, f"BoxUsage:{item.instance_type}")
        population[key] = population.get(key, 0) + 1

    for index, item in enumerate(generations, start=1):
        fragment = f"BoxUsage:{item.instance_type}"
        priced = shape_model.price(
            store,
            shape_model.Shape(
                resource=item.instance, service="Amazon EC2",
                usage_type_fragment=fragment, region=item.region,
            ),
            sharing=population.get((item.region, fragment), 1),
            months=months,
        )
        if priced is None:
            continue
        cost, basis = priced
        saving = cost * GENERATION_DISCOUNT
        if saving < 0.25:
            continue

        findings.append(
            Finding(
                id=f"old-generation-{index:03d}",
                rule_id="superseded-instance-generation",
                title=f"{item.name} runs on {item.instance_type}, a generation "
                      f"{item.replacement} replaced",
                waste_class=WasteClass.PRICE,
                monthly_saving=saving,
                confidence=Confidence.DERIVED,
                risk=Risk.LOW,
                evidence=[
                    f"{item.instance_type} in {item.region}, superseded by "
                    f"{item.replacement}, which AWS prices below it",
                    f"${cost:,.2f}/month — {basis}",
                    "Same architecture and the same image, so this is a stop, "
                    "a type change and a start — not a rebuild",
                ],
                fix=(
                    f"Change the instance type from {item.instance_type} to "
                    f"{item.replacement}. It needs a stop and start."
                ),
                blast_radius=(
                    "The instance stops and restarts. Sessions drop and "
                    "instance-store volumes do not survive the stop."
                ),
                rollback="Set the type back. Same short outage.",
                failure_statement=(
                    f"The saving is a list-price ratio, quoted at "
                    f"{GENERATION_DISCOUNT * 100:.0f}% which is the low end of "
                    "the range. Two real differences: t3 bills CPU credits "
                    "under unlimited mode by default, so a bursty workload can "
                    "cost more rather than less until that is set to standard; "
                    "and older AMIs without ENA support will not boot on the "
                    "newer family."
                ),
                resource_id=item.instance,
                region=item.region,
                lens="AWS Well-Architected Framework",
                best_practice="COST05-BP04",
                detail={"from": item.instance_type, "to": item.replacement},
            )
        )

    return findings
