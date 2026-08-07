"""Is anything actually using this?

The bill answers a different question from the one people ask. It says what you
are provisioned for; it is silent on whether a single request ever arrived.
Those come apart badly. A dormant account bills exactly like a busy one, because
you are charged for capacity standing ready rather than for work done.

That gap produced a real and embarrassing result. Analysing only the bill, the
tool reported 67% of an account as avoidable. Asking CloudWatch whether anything
used it showed zero App Runner requests, zero DynamoDB reads and writes across
every table, zero IoT messages published on an IoT backend, and zero VPN
connections. The account was dead. The honest figure was 100%.

So this module asks the other question. For each service it knows, it reads the
one metric that means "work happened" and reports what came back. Zero is the
finding.
"""

from __future__ import annotations

import concurrent.futures as futures
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

# service -> (namespace, metric, dimension name, region hint)
#
# One metric per service, chosen to mean "somebody used this" rather than
# "this exists". Invocations, not concurrency. Requests, not instances.
# The dimension a service publishes its metric against. CloudWatch does no
# implicit aggregation: asking for AWS/EC2 NetworkIn with no dimensions matches
# the (nonexistent) dimensionless series and returns nothing, which reads
# exactly like a fleet doing no work. Every query has to name the dimension and
# sum across it.
ACTIVITY_METRICS: dict[str, tuple[str, str, str | None]] = {
    "AWS App Runner": ("AWS/AppRunner", "RequestCount", "ServiceName"),
    "AWS Lambda": ("AWS/Lambda", "Invocations", "FunctionName"),
    "Amazon DynamoDB": ("AWS/DynamoDB", "ConsumedReadCapacityUnits", "TableName"),
    "Amazon Elastic Load Balancing": (
        "AWS/ApplicationELB", "RequestCount", "LoadBalancer",
    ),
    "Amazon Relational Database Service": (
        "AWS/RDS", "DatabaseConnections", "DBInstanceIdentifier",
    ),
    "Amazon Elastic Compute Cloud - Compute": ("AWS/EC2", "NetworkIn", "InstanceId"),
    "AWS IoT": ("AWS/IoT", "PublishIn.Success", None),
    "Amazon Simple Notification Service": (
        "AWS/SNS", "NumberOfMessagesPublished", "TopicName",
    ),
    "Amazon Simple Queue Service": (
        "AWS/SQS", "NumberOfMessagesSent", "QueueName",
    ),
    "Amazon API Gateway": ("AWS/ApiGateway", "Count", "ApiName"),
}

DEFAULT_WINDOW_DAYS = 30


@dataclass(frozen=True)
class Activity:
    service: str
    metric: str
    value: float | None      # None = we could not measure it
    window_days: int
    regions: tuple[str, ...] = ()

    @property
    def measured(self) -> bool:
        return self.value is not None

    @property
    def idle(self) -> bool:
        return self.value == 0.0

    def describe(self) -> str:
        if not self.measured:
            return f"{self.service}: no {self.metric} metric available"
        where = f" across {len(self.regions)} region(s)" if self.regions else ""
        return (
            f"{self.service}: {self.value:,.0f} {self.metric} "
            f"in {self.window_days} days{where}"
        )


def probe(
    services: list[str],
    *,
    profile: str | None = None,
    regions: tuple[str, ...] | None = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
) -> list[Activity]:
    """Ask each service whether anything used it.

    Account-wide totals, not per resource: the question is whether the service
    did any work at all, and a total of zero answers it for every resource
    underneath at once.

    `regions` must be the regions the account actually spends in. Guessing a
    default here is how this went badly wrong: probing only us-east-1 and
    us-west-2 on an account running entirely in ap-south-1 found no metrics,
    read that as no activity, and recommended deleting a live production fleet.
    An empty or unknown region list now yields "unmeasurable", never "idle".
    """
    import boto3

    if not regions:
        # No idea where this account runs, so no basis for any claim about it.
        return [
            Activity(
                service=service,
                metric=ACTIVITY_METRICS[service][1],
                value=None,
                window_days=window_days,
            )
            for service in services
            if service in ACTIVITY_METRICS
        ]

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=window_days)

    try:
        session = boto3.Session(profile_name=profile) if profile else boto3.Session()
    except Exception:
        return []

    wanted = [(s, *ACTIVITY_METRICS[s]) for s in services if s in ACTIVITY_METRICS]

    # One task per service/region pair, run concurrently. Serially this was
    # minutes on a multi-region account, which is long enough that nobody waits.
    tasks = [
        (service, namespace, metric, dimension, region)
        for service, namespace, metric, dimension in wanted
        for region in regions
    ]

    probed: dict[tuple[str, str], float | None] = {}
    with futures.ThreadPoolExecutor(max_workers=min(16, max(len(tasks), 1))) as pool:
        submitted = {
            pool.submit(
                _sum_metric, session, region, namespace, metric, start, end,
                window_days, dimension,
            ): (service, region)
            for service, namespace, metric, dimension, region in tasks
        }
        for future in futures.as_completed(submitted):
            key = submitted[future]
            try:
                probed[key] = future.result()
            except Exception:
                probed[key] = None

    results: list[Activity] = []
    for service, namespace, metric, _dim in wanted:
        values = [probed.get((service, r)) for r in regions]
        answered = [v for v in values if v is not None]

        # If not one region answered, we did not measure this — we failed to.
        results.append(
            Activity(
                service=service,
                metric=metric,
                value=sum(answered) if answered else None,
                window_days=window_days,
                regions=tuple(regions),
            )
        )
    return results


def _search_expression(
    namespace: str, dimension: str | None, metric: str, *, aggregate: bool
) -> str:
    """A CloudWatch metric-math SEARCH, optionally summed.

    With SUM it gives one total for the service; without, one series per
    resource. Built here so the quoting is written once — nesting single
    quotes inside an f-string inside a JSON payload is easy to get wrong and
    silently returns nothing when it is.
    """
    selector = f"{{{namespace},{dimension}}}" if dimension else f"{{{namespace}}}"
    search = "SEARCH('" + selector + ' MetricName="' + metric + "\"', 'Sum', 3600)"
    return f"SUM({search})" if aggregate else search


def _sum_metric(
    session, region, namespace, metric, start, end, window_days, dimension=None
) -> float | None:
    """Total a metric across every resource in one region, or None if absent.

    Two traps, both of which produced confident wrong answers.

    CloudWatch does not aggregate implicitly. `get_metric_statistics` with no
    dimensions matches only the dimensionless series, which for AWS/EC2 does
    not exist — so a fleet of busy instances returned zero. The query has to
    fan out across the dimension and sum, which is what SEARCH does.

    And an empty result means either "did no work" or "is not here", which
    demand opposite conclusions. ListMetrics separates them: no published
    metric means the service is absent and we know nothing.
    """
    try:
        client = session.client("cloudwatch", region_name=region)
        if not client.list_metrics(Namespace=namespace, MetricName=metric).get("Metrics"):
            return None

        response = client.get_metric_data(
            MetricDataQueries=[
                {
                    "Id": "total",
                    "Expression": _search_expression(
                        namespace, dimension, metric, aggregate=True
                    ),
                    "ReturnData": True,
                }
            ],
            StartTime=start,
            EndTime=end,
            ScanBy="TimestampAscending",
        )
    except Exception:
        return None

    for result in response.get("MetricDataResults", []):
        if result.get("Id") == "total":
            return float(sum(result.get("Values") or []))
    return 0.0


@dataclass(frozen=True)
class ResourceActivity:
    """One resource's own activity, not its service's."""

    service: str
    resource: str          # the dimension value: instance id, table name, ...
    metric: str
    value: float
    region: str
    window_days: int

    @property
    def idle(self) -> bool:
        return self.value <= 0.0


def probe_resources(
    services: list[str],
    *,
    profile: str | None = None,
    regions: tuple[str, ...] | None = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
) -> list[ResourceActivity]:
    """Activity for each individual resource, not each service.

    Service-level totals answer "is anything using this service", which hides
    the case that matters most: nine dead instances beside one busy one look
    exactly like ten healthy ones. SEARCH returns a series per resource, so
    dropping the SUM gives the per-resource answer at the same API cost.
    """
    import boto3

    if not regions:
        return []

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=window_days)

    try:
        session = boto3.Session(profile_name=profile) if profile else boto3.Session()
    except Exception:
        return []

    tasks = [
        (service, *ACTIVITY_METRICS[service], region)
        for service in services
        if service in ACTIVITY_METRICS and ACTIVITY_METRICS[service][2]
        for region in regions
    ]

    found: list[ResourceActivity] = []
    with futures.ThreadPoolExecutor(max_workers=min(16, max(len(tasks), 1))) as pool:
        submitted = {
            pool.submit(
                _per_resource, session, region, namespace, metric, dimension,
                start, end, window_days,
            ): (service, region)
            for service, namespace, metric, dimension, region in tasks
        }
        for future in futures.as_completed(submitted):
            service, region = submitted[future]
            try:
                rows = future.result()
            except Exception:
                continue
            for resource, value, metric in rows:
                found.append(
                    ResourceActivity(
                        service=service, resource=resource, metric=metric,
                        value=value, region=region, window_days=window_days,
                    )
                )
    return found


def _per_resource(
    session, region, namespace, metric, dimension, start, end, window_days
) -> list[tuple[str, float, str]]:
    """One row per resource publishing this metric in this region."""
    try:
        client = session.client("cloudwatch", region_name=region)
        if not client.list_metrics(Namespace=namespace, MetricName=metric).get("Metrics"):
            return []

        response = client.get_metric_data(
            MetricDataQueries=[
                {
                    "Id": "per_resource",
                    # No SUM: one series per resource is exactly the point.
                    "Expression": _search_expression(
                        namespace, dimension, metric, aggregate=False
                    ),
                    "ReturnData": True,
                }
            ],
            StartTime=start,
            EndTime=end,
            ScanBy="TimestampAscending",
            MaxDatapoints=100_800,
        )
    except Exception:
        return []

    rows = []
    for result in response.get("MetricDataResults", []):
        label = result.get("Label") or ""
        # SEARCH labels each series with its dimension value, sometimes
        # prefixed by the metric name.
        resource = label.split()[-1] if label else ""
        if not resource:
            continue
        rows.append((resource, float(sum(result.get("Values") or [])), metric))
    return rows


def dormancy(activities: list[Activity]) -> tuple[int, int]:
    """(idle services, services we could measure)."""
    measured = [a for a in activities if a.measured]
    return sum(1 for a in measured if a.idle), len(measured)
