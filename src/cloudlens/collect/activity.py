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

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

# service -> (namespace, metric, dimension name, region hint)
#
# One metric per service, chosen to mean "somebody used this" rather than
# "this exists". Invocations, not concurrency. Requests, not instances.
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

    @property
    def measured(self) -> bool:
        return self.value is not None

    @property
    def idle(self) -> bool:
        return self.value == 0.0

    def describe(self) -> str:
        if not self.measured:
            return f"{self.service}: no {self.metric} metric available"
        return (
            f"{self.service}: {self.value:,.0f} {self.metric} "
            f"in {self.window_days} days"
        )


def probe(
    services: list[str],
    *,
    profile: str | None = None,
    regions: tuple[str, ...] = ("us-east-1", "us-west-2"),
    window_days: int = DEFAULT_WINDOW_DAYS,
) -> list[Activity]:
    """Ask each service whether anything used it.

    Account-wide totals, not per resource: the question is whether the service
    did any work at all, and a total of zero answers it for every resource
    underneath at once. Cheaper than enumerating, and harder to argue with.
    """
    import boto3

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=window_days)
    results: list[Activity] = []

    try:
        session = boto3.Session(profile_name=profile) if profile else boto3.Session()
    except Exception:
        return []

    for service in services:
        spec = ACTIVITY_METRICS.get(service)
        if spec is None:
            continue
        namespace, metric, _ = spec

        total: float | None = None
        for region in regions:
            value = _sum_metric(session, region, namespace, metric, start, end, window_days)
            if value is not None:
                total = (total or 0.0) + value

        results.append(
            Activity(
                service=service, metric=metric, value=total, window_days=window_days
            )
        )
    return results


def _sum_metric(session, region, namespace, metric, start, end, window_days) -> float | None:
    try:
        client = session.client("cloudwatch", region_name=region)
        response = client.get_metric_statistics(
            Namespace=namespace,
            MetricName=metric,
            StartTime=start,
            EndTime=end,
            Period=window_days * 86_400,
            Statistics=["Sum"],
        )
    except Exception:
        return None

    points = response.get("Datapoints") or []
    return sum(p.get("Sum", 0.0) for p in points) if points else 0.0


def dormancy(activities: list[Activity]) -> tuple[int, int]:
    """(idle services, services we could measure)."""
    measured = [a for a in activities if a.measured]
    return sum(1 for a in measured if a.idle), len(measured)
