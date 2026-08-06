"""Edge costs — pricing the connections, not just the boxes.

The flagship finding: traffic reaching S3 or DynamoDB through a NAT gateway,
when a gateway VPC endpoint would carry it for nothing. Every byte on that path
is billed twice — once for NAT data processing and once for the transfer — and
the fix is a route table entry that costs zero and risks nothing.

This is the finding that needs three things at once, which is why it is hard to
copy: flow logs to see the path, the CUR to know what the customer actually
pays for that path, and the resource graph to know which NAT gateway is
involved.

Honest scope: Vantage and Algomox sell flow-log network cost analysis. The
narrower claim is free, zero-setup, and joined to the code.
"""

from __future__ import annotations

from dataclasses import dataclass

from cloudlens.analyze.findings import Confidence, Finding, Risk, WasteClass
from cloudlens.ingest.cur import LINES
from cloudlens.ingest.flowlogs import TABLE as FLOW_TABLE
from cloudlens.ingest.flowlogs import FlowLogs
from cloudlens.model.provenance import Attribution
from cloudlens.store import Store

BYTES_PER_GB = 1024**3

# Services reachable through a *gateway* endpoint, which AWS provides free of
# charge. Interface endpoints have an hourly cost, so they are a different
# trade-off and deliberately not claimed here.
GATEWAY_ENDPOINT_SERVICES = ("S3", "DYNAMODB")


@dataclass(frozen=True)
class Edge:
    source: str
    destination: str
    gigabytes: float
    monthly_cost: float
    path: str


def _quote(value: str) -> str:
    return value.replace("'", "''")


def nat_gateway_ids(store: Store) -> list[str]:
    """NAT gateways this account is billed for, from the CUR."""
    return [
        row[0]
        for row in store.rows(
            f"""
            SELECT DISTINCT resource_id FROM {LINES}
            WHERE usage_type LIKE '%NatGateway%'
              AND resource_id IS NOT NULL AND resource_id <> ''
            """
        )
    ]


def nat_processing_rate(store: Store) -> float | None:
    """The account's own per-GB NAT data processing rate.

    Derived from the bill rather than a price list, so a customer with an EDP
    gets their real number.
    """
    row = store.one(
        f"""
        SELECT SUM(net_amortized_cost), SUM(usage_amount) FROM {LINES}
        WHERE usage_type LIKE '%NatGateway-Bytes%'
          AND usage_amount > 0
        """
    )
    if not row or not row[1]:
        return None
    return row[0] / row[1]


def analyze(
    store: Store,
    flow_logs: FlowLogs,
    *,
    attributions: list[Attribution] | None = None,
    months: int = 1,
    min_saving: float = 1.0,
) -> list[Finding]:
    """Find traffic paying a NAT toll that a free endpoint would carry."""
    if not flow_logs.supports_service_edges:
        # Without pkt-dst-aws-service we cannot tell S3 traffic from any other
        # egress. Say nothing rather than guess.
        return []

    rate = nat_processing_rate(store)
    if rate is None:
        return []

    nat_ids = nat_gateway_ids(store)
    if not nat_ids:
        return []

    owners = {a.resource.resource_id: a for a in (attributions or [])}
    services = ", ".join(f"'{s}'" for s in GATEWAY_ENDPOINT_SERVICES)
    nat_list = ", ".join(f"'{_quote(n)}'" for n in nat_ids)

    # Restricted to NAT interfaces on purpose. Traffic already reaching S3 by
    # some other path is paying no NAT toll, so flagging it would invent a
    # saving that does not exist.
    rows = store.rows(
        f"""
        SELECT
            "pkt-dst-aws-service"          AS service,
            "interface-id"                 AS interface_id,
            SUM(TRY_CAST("bytes" AS DOUBLE)) AS total_bytes,
            COUNT(*)                       AS flows
        FROM {FLOW_TABLE}
        WHERE upper("pkt-dst-aws-service") IN ({services})
          AND lower("action") = 'accept'
          AND "interface-id" IN ({nat_list})
        GROUP BY 1, 2
        HAVING SUM(TRY_CAST("bytes" AS DOUBLE)) > 0
        ORDER BY total_bytes DESC
        """
    )

    findings = []
    for index, (service, interface_id, total_bytes, flows) in enumerate(rows, start=1):
        gigabytes = (total_bytes or 0) / BYTES_PER_GB
        saving = (gigabytes * rate) / max(months, 1)
        if saving < min_saving:
            continue

        attribution = owners.get(interface_id)
        findings.append(
            Finding(
                id=f"nat-gateway-endpoint-{index:03d}",
                rule_id="nat-avoidable-via-gateway-endpoint",
                title=f"{service} traffic paying a NAT toll a free endpoint would carry",
                waste_class=WasteClass.ARCHITECTURE,
                monthly_saving=saving,
                confidence=Confidence.MEASURED,
                risk=Risk.NONE,
                evidence=[
                    f"{gigabytes:,.1f} GB reached {service} across {flows:,} flows "
                    f"via {interface_id}",
                    f"NAT data processing costs ${rate:.4f}/GB at your effective "
                    "rate, derived from your own bill",
                    f"A gateway VPC endpoint for {service} costs nothing and "
                    "removes this charge entirely",
                ],
                blast_radius=(
                    "A route table change. Traffic to the service shifts to the "
                    "endpoint; nothing else on the route table is affected."
                ),
                rollback="Delete the endpoint. Traffic reverts to the NAT path immediately.",
                failure_statement=(
                    "A gateway endpoint applies to every subnet on the route "
                    "tables you attach it to. If something in those subnets "
                    "reaches the service through a proxy or an allow-listed NAT "
                    "address, that path changes."
                ),
                fix=(
                    f"Create a gateway VPC endpoint for {service} and attach it "
                    "to the route tables serving these subnets."
                ),
                resource_id=interface_id,
                lens="AWS Well-Architected Framework",
                best_practice="COST08-BP02",
                owner=attribution.owner if attribution else None,
                team=attribution.team if attribution else None,
                code_path=attribution.code_path if attribution else None,
                code_line=attribution.code_line if attribution else None,
                detail={
                    "service": service,
                    "gigabytes": gigabytes,
                    "flows": flows,
                    "rate_per_gb": rate,
                },
            )
        )
    return findings


def top_edges(store: Store, flow_logs: FlowLogs, *, limit: int = 20) -> list[Edge]:
    """The busiest service edges, for the report's network section."""
    if not flow_logs.supports_service_edges:
        return []

    rate = nat_processing_rate(store) or 0.0
    rows = store.rows(
        f"""
        SELECT
            COALESCE("interface-id", 'unknown')       AS source,
            COALESCE("pkt-dst-aws-service", 'other')  AS destination,
            SUM(TRY_CAST("bytes" AS DOUBLE))          AS total_bytes
        FROM {FLOW_TABLE}
        WHERE lower("action") = 'accept'
        GROUP BY 1, 2
        ORDER BY total_bytes DESC
        LIMIT {int(limit)}
        """
    )
    return [
        Edge(
            source=source,
            destination=destination,
            gigabytes=(total or 0) / BYTES_PER_GB,
            monthly_cost=((total or 0) / BYTES_PER_GB) * rate,
            path="nat" if destination in GATEWAY_ENDPOINT_SERVICES else "other",
        )
        for source, destination, total in rows
    ]
