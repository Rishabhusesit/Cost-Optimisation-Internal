"""Check a credential against what cloudlens actually calls.

Handing this to someone else exposed a problem the tests could not: the tool
degrades quietly. A missing permission makes one analyser return nothing,
which is indistinguishable from that analyser finding nothing — so a report
built on half the checks looks exactly like a clean account.

The documented IAM policy had drifted nine actions behind the code, and
because it denies by NotAction it actively blocked what it had not caught up
with. Anyone building a role from that file would have seen a short, confident,
badly incomplete report.

So this asks AWS directly, one cheap read per permission, and says what each
one buys. It is the first thing to run on an account that is not yours.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from botocore.exceptions import NoCredentialsError

# Not fatal on their own — the tool still runs without them, with less to say.
OPTIONAL = "optional"
REQUIRED = "required"


@dataclass(frozen=True)
class Check:
    action: str
    unlocks: str
    importance: str


@dataclass(frozen=True)
class Result:
    check: Check
    granted: bool
    detail: str = ""

    @property
    def blocking(self) -> bool:
        return not self.granted and self.check.importance == REQUIRED


CHECKS: tuple[Check, ...] = (
    Check("ce:GetCostAndUsage", "the bill itself — nothing works without it", REQUIRED),
    Check("ce:GetSavingsPlansPurchaseRecommendation",
          "what a Savings Plan would save, computed by AWS", OPTIONAL),
    Check("cloudwatch:ListMetrics",
          "telling 'unused' apart from 'not visible from here'", REQUIRED),
    Check("cloudwatch:GetMetricStatistics",
          "idle resources, oversized instances, dead load balancers", REQUIRED),
    Check("cloudwatch:DescribeAlarms", "custom metrics nobody watches", OPTIONAL),
    Check("ec2:DescribeInstances", "instance sizes, so an idle one can be priced",
          OPTIONAL),
    Check("ec2:DescribeNatGateways", "NAT gateways carrying no traffic", OPTIONAL),
    Check("elasticloadbalancing:DescribeLoadBalancers",
          "load balancers serving nothing", OPTIONAL),
    Check("rds:DescribeDBInstances",
          "databases with no connections, priced by instance class", OPTIONAL),
    Check("ecr:DescribeRepositories", "container images left behind by builds",
          OPTIONAL),
    Check("freetier:GetFreeTierUsage",
          "charges sitting just over a free allowance", OPTIONAL),
)


def run(*, profile: str | None = None, region: str = "us-east-1") -> list[Result]:
    """One cheap read per permission. Nothing is written, nothing is changed."""
    import boto3

    try:
        session = boto3.Session(profile_name=profile) if profile else boto3.Session()
    except Exception as exc:
        return [Result(check, False, str(exc)[:80]) for check in CHECKS]

    end = date.today()
    start = end - timedelta(days=2)
    probes = {
        "ce:GetCostAndUsage": lambda: session.client("ce", region_name=region)
        .get_cost_and_usage(
            TimePeriod={"Start": start.isoformat(), "End": end.isoformat()},
            Granularity="DAILY", Metrics=["UnblendedCost"],
        ),
        "ce:GetSavingsPlansPurchaseRecommendation":
            lambda: session.client("ce", region_name=region)
            .get_savings_plans_purchase_recommendation(
                SavingsPlansType="COMPUTE_SP", TermInYears="ONE_YEAR",
                PaymentOption="NO_UPFRONT", LookbackPeriodInDays="SEVEN_DAYS",
            ),
        "cloudwatch:ListMetrics": lambda: session.client(
            "cloudwatch", region_name=region).list_metrics(Namespace="AWS/EC2"),
        "cloudwatch:GetMetricStatistics": lambda: session.client(
            "cloudwatch", region_name=region).get_metric_statistics(
                Namespace="AWS/EC2", MetricName="CPUUtilization",
                StartTime=start, EndTime=end, Period=86400, Statistics=["Average"],
            ),
        "cloudwatch:DescribeAlarms": lambda: session.client(
            "cloudwatch", region_name=region).describe_alarms(MaxRecords=1),
        "ec2:DescribeInstances": lambda: session.client(
            "ec2", region_name=region).describe_instances(MaxResults=5),
        "ec2:DescribeNatGateways": lambda: session.client(
            "ec2", region_name=region).describe_nat_gateways(MaxResults=5),
        "elasticloadbalancing:DescribeLoadBalancers": lambda: session.client(
            "elbv2", region_name=region).describe_load_balancers(PageSize=1),
        "rds:DescribeDBInstances": lambda: session.client(
            "rds", region_name=region).describe_db_instances(MaxRecords=20),
        "ecr:DescribeRepositories": lambda: session.client(
            "ecr", region_name=region).describe_repositories(maxResults=1),
        "freetier:GetFreeTierUsage": lambda: session.client(
            "freetier", region_name=region).get_free_tier_usage(maxResults=1),
    }

    results = []
    for check in CHECKS:
        probe = probes.get(check.action)
        if probe is None:
            continue
        try:
            probe()
            results.append(Result(check, True))
        except NoCredentialsError:
            # The first thing a new user gets wrong, and it used to read as a
            # clean pass: botocore raises this with no error code, and treating
            # a missing code as "permitted" told someone with no credentials at
            # all that every permission was granted.
            results.append(Result(check, False, "no credentials"))
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
            # An empty account answers "nothing here", which is a grant and not
            # a denial. Only these specific codes mean that; anything else,
            # including no code at all, is not evidence of permission.
            if code in ("ValidationException", "InvalidParameterValue"):
                results.append(Result(check, True, "no data, but permitted"))
            else:
                results.append(Result(check, False, code or type(exc).__name__))
    return results


def caller(*, profile: str | None = None) -> str | None:
    """Who the credential is, so a surprising report can be traced to it."""
    import boto3

    try:
        session = boto3.Session(profile_name=profile) if profile else boto3.Session()
        identity = session.client("sts").get_caller_identity()
        return f"{identity.get('Account')} as {identity.get('Arn', '').split('/')[-1]}"
    except Exception:
        return None
