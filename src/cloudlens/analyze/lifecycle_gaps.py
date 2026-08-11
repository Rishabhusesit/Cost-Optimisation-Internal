"""Things that accumulate because nothing was ever set to remove them.

Two charges that grow quietly and that no bill-only rule can see, because the
bill shows a storage or metric total and never says how much of it anybody
wanted:

  - Container images left behind by CI. Every build pushes a new image and
    retags `latest`, orphaning the previous one. Without a lifecycle policy
    the orphans stay forever. On a real account, 9.78 GB of 94.70 GB was
    untagged — images no deployment can reference, because they have no name.

  - Custom metrics nobody watches. Container Insights and application metrics
    bill per metric per month whether or not anything reads them. One account
    published 331 metric-months into ECS/ContainerInsights with nineteen
    alarms configured, none of which referenced a single one.

The second is deliberately the weaker claim of the two. An alarm is proof a
metric is watched; the absence of an alarm is not proof it is ignored, because
a dashboard or a person in the console leaves no trace we can query.
"""

from __future__ import annotations

from dataclasses import dataclass

from cloudlens.analyze.findings import Confidence, Finding, Risk, WasteClass

# Below this the finding costs more attention than it returns.
MIN_SAVING = 0.25


@dataclass(frozen=True)
class UntaggedImages:
    region: str
    gigabytes: float
    images: int
    repositories: int
    repositories_without_policy: int


@dataclass(frozen=True)
class UnwatchedMetrics:
    region: str
    namespaces: tuple[str, ...]
    metric_names: int
    alarms_configured: int


def probe_ecr(
    *, profile: str | None = None, regions: tuple[str, ...] = ()
) -> list[UntaggedImages]:
    """Measure untagged image bytes, rather than assume a policy would help.

    An untagged image is one no deployment can reference by name. That is a
    stronger signal than a missing lifecycle policy on its own: a repository
    can lack a policy and hold nothing but current releases.
    """
    import boto3

    out = []
    for region in regions or ("us-east-1",):
        try:
            session = (
                boto3.Session(profile_name=profile) if profile else boto3.Session()
            )
            ecr = session.client("ecr", region_name=region)
            repositories = [
                repo for page in ecr.get_paginator("describe_repositories").paginate()
                for repo in page.get("repositories", [])
            ]
        except Exception:
            continue

        total_bytes = 0
        total_images = 0
        without_policy = 0

        for repo in repositories:
            name = repo["repositoryName"]
            try:
                ecr.get_lifecycle_policy(repositoryName=name)
            except Exception:
                without_policy += 1

            try:
                for page in ecr.get_paginator("describe_images").paginate(
                    repositoryName=name
                ):
                    for image in page.get("imageDetails", []):
                        if not image.get("imageTags"):
                            total_bytes += image.get("imageSizeInBytes", 0)
                            total_images += 1
            except Exception:
                continue

        if total_images:
            out.append(
                UntaggedImages(
                    region=region,
                    gigabytes=total_bytes / 1e9,
                    images=total_images,
                    repositories=len(repositories),
                    repositories_without_policy=without_policy,
                )
            )
    return out


def probe_metrics(
    *, profile: str | None = None, regions: tuple[str, ...] = ()
) -> list[UnwatchedMetrics]:
    """Custom metrics that no alarm reads.

    Only custom namespaces. AWS's own metrics are free, so an unwatched
    AWS/EC2 metric costs nothing and is not a finding.
    """
    import boto3

    out = []
    for region in regions or ("us-east-1",):
        try:
            session = (
                boto3.Session(profile_name=profile) if profile else boto3.Session()
            )
            cw = session.client("cloudwatch", region_name=region)
            alarms = [
                alarm for page in cw.get_paginator("describe_alarms").paginate()
                for alarm in page.get("MetricAlarms", [])
            ]
        except Exception:
            continue

        watched = {
            (alarm.get("Namespace"), alarm.get("MetricName"))
            for alarm in alarms
            if alarm.get("MetricName")
        }
        # An alarm built on metric math names its inputs here instead.
        for alarm in alarms:
            for item in alarm.get("Metrics", []) or []:
                stat = (item.get("MetricStat") or {}).get("Metric") or {}
                if stat.get("MetricName"):
                    watched.add((stat.get("Namespace"), stat["MetricName"]))

        custom = {
            (metric["Namespace"], metric["MetricName"])
            for page in cw.get_paginator("list_metrics").paginate()
            for metric in page.get("Metrics", [])
            if not metric["Namespace"].startswith("AWS/")
        }
        unwatched = custom - watched
        if not unwatched:
            continue

        out.append(
            UnwatchedMetrics(
                region=region,
                namespaces=tuple(sorted({ns for ns, _ in unwatched})),
                metric_names=len(unwatched),
                alarms_configured=len(alarms),
            )
        )
    return out


def _rate(store, fragment: str, region: str) -> tuple[float, float] | None:
    """The account's own price and billed quantity for a usage type."""
    from cloudlens.ingest.cur import LINES

    rows = store.rows(
        f"""
        SELECT SUM(net_amortized_cost), SUM(usage_amount)
        FROM {LINES}
        WHERE usage_type LIKE ?
          AND usage_amount > 0
          AND (region = ? OR region IS NULL OR region = '')
        """,
        [f"%{fragment}%", region],
    )
    if not rows:
        return None
    cost, quantity = rows[0]
    if not cost or not quantity or quantity <= 0:
        return None
    return float(cost) / float(quantity), float(quantity)


def analyse(
    store,
    images: list[UntaggedImages],
    metrics: list[UnwatchedMetrics],
    *,
    months: int = 1,
) -> list[Finding]:
    findings: list[Finding] = []

    for index, item in enumerate(images, start=1):
        priced = _rate(store, "TimedStorage-ByteHrs", item.region)
        if priced is None:
            continue
        per_gb, _ = priced
        saving = item.gigabytes * per_gb
        if saving < MIN_SAVING:
            continue

        findings.append(
            Finding(
                id=f"ecr-untagged-{index:03d}",
                rule_id="untagged-container-images",
                title="Container images left behind by builds, with nothing to remove them",
                waste_class=WasteClass.LIFECYCLE,
                monthly_saving=saving,
                confidence=Confidence.MEASURED,
                risk=Risk.LOW,
                evidence=[
                    f"{item.gigabytes:,.2f} GB across {item.images} untagged "
                    f"image(s) in {item.region} — no deployment can reference "
                    "these, because they have no name",
                    f"${per_gb:.4f}/GB-month at this account's own ECR rate, "
                    f"so ${saving:,.2f}/month",
                    f"{item.repositories_without_policy} of {item.repositories} "
                    "repositories have no lifecycle policy, so the pile grows "
                    "with every build",
                ],
                fix=(
                    "Add an ECR lifecycle policy expiring untagged images after "
                    "a few days. It runs daily and needs no further attention."
                ),
                blast_radius=(
                    "An untagged image pinned by digest somewhere — a Kubernetes "
                    "manifest or a pipeline that resolved the digest once — stops "
                    "resolving. That fails at pull time, not at deploy time."
                ),
                rollback="Rebuild and push the image. The digest changes.",
                failure_statement=(
                    "Untagged does not mean unused. A rollback target, an image "
                    "referenced by digest, or a release whose tag was moved all "
                    "look identical to build residue from here. Set the expiry "
                    "window wide enough to cover how far back you would roll."
                ),
                resource_id=f"ecr:{item.region}",
                region=item.region,
                lens="AWS Well-Architected Framework",
                best_practice="COST04-BP05",
                detail={"gigabytes": item.gigabytes, "images": item.images},
            )
        )

    for index, item in enumerate(metrics, start=1):
        priced = _rate(store, "CW:MetricsUsage", item.region)
        if priced is None:
            continue
        _, quantity = priced
        rows = store.rows(
            "SELECT SUM(net_amortized_cost) FROM cur_lines "
            "WHERE usage_type LIKE '%CW:MetricsUsage%'"
        )
        total = float(rows[0][0] or 0.0) / max(months, 1)
        if total < MIN_SAVING:
            continue

        findings.append(
            Finding(
                id=f"unwatched-metrics-{index:03d}",
                rule_id="custom-metrics-no-alarm",
                title="Custom metrics billed monthly with no alarm reading them",
                waste_class=WasteClass.LIFECYCLE,
                monthly_saving=total,
                # Bounded, not measured. An alarm proves a metric is watched;
                # no alarm does not prove it is ignored, because a dashboard or
                # somebody in the console leaves nothing we can query.
                confidence=Confidence.BOUNDED,
                risk=Risk.MEDIUM,
                evidence=[
                    f"{item.metric_names} custom metric name(s) in "
                    f"{', '.join(item.namespaces)} and not one is referenced by "
                    f"any of the {item.alarms_configured} alarm(s) configured",
                    f"${total:,.2f}/month of custom metric charges in "
                    f"{item.region}; AWS's own metrics are free, so this is "
                    "entirely metrics something chose to publish",
                    f"{quantity:,.0f} metric-months billed across the period",
                ],
                fix=(
                    "Turn off the publisher for the metrics nobody watches — for "
                    "Container Insights that is one setting per cluster. Keep "
                    "whatever a dashboard or a runbook actually opens."
                ),
                blast_radius=(
                    "The metrics stop being collected, so the data is not there "
                    "during the next incident. Nothing running is affected."
                ),
                rollback=(
                    "Re-enable the publisher. History does not come back — "
                    "collection resumes from the moment it is switched on."
                ),
                failure_statement=(
                    "No alarm is weaker evidence than it looks. A dashboard, a "
                    "weekly report, or an engineer who opens the console during "
                    "an incident all read metrics without leaving anything we "
                    "can query. Ask whoever runs the service before switching "
                    "off their visibility."
                ),
                resource_id=f"cloudwatch:{item.region}",
                region=item.region,
                lens="AWS Well-Architected Framework",
                best_practice="COST04-BP05",
                detail={"namespaces": list(item.namespaces)},
            )
        )

    return findings
