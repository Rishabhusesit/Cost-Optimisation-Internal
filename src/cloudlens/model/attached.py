"""Charges that die with a resource, and belong in its saving.

A finding that says "delete this" prices the thing being deleted and stops
there. But resources drag charges behind them: an endpoint holds public IPv4
addresses, an instance holds EBS volumes, and none of those survive the
deletion either.

Found on a real account. The Client VPN finding priced $148.56 of endpoint
hours and ignored the $13.03 of public IPv4 sitting on that endpoint's own
network interfaces — 9% of the saving, invisible, and gone the moment the
endpoint is. Meanwhile `cloudlens coverage` listed that same $13.03 under "no
rule looks at this", which was true and unhelpful: a rule did look at the
thing that owns it.

Under-reporting is the gentler error but it is still an error, and on a tool
whose argument is that its numbers are exact it is the more damaging one.
"""

from __future__ import annotations

from dataclasses import dataclass

# AWS has charged for every public IPv4 address since February 2024, attached
# or not, so any resource holding one carries this whether anyone noticed.
IPV4_USAGE_TYPE = "PublicIPv4:InUseAddress"
EBS_USAGE_TYPES = ("EBS:VolumeUsage",)


@dataclass(frozen=True)
class Attached:
    """A charge that ends when its owner does."""

    what: str
    monthly_cost: float
    detail: str


def _addresses_by_owner(
    session, region: str
) -> dict[str, int]:
    """How many public IPv4 addresses each resource holds.

    Network interfaces name their owner differently depending on what made
    them: an EC2 instance by id, and a managed service — Client VPN, NAT
    gateway, load balancer — in the description, because the interface is
    owned by AWS on the service's behalf.
    """
    try:
        interfaces = (
            session.client("ec2", region_name=region)
            .describe_network_interfaces().get("NetworkInterfaces", [])
        )
    except Exception:
        return {}

    owners: dict[str, int] = {}
    for interface in interfaces:
        if not (interface.get("Association") or {}).get("PublicIp"):
            continue

        instance = (interface.get("Attachment") or {}).get("InstanceId")
        description = interface.get("Description", "")
        for owner in filter(None, (instance, *_owners_in(description))):
            owners[owner] = owners.get(owner, 0) + 1
    return owners


def _owners_in(description: str) -> tuple[str, ...]:
    """Resource ids a managed interface's description mentions.

    AWS writes these as free text — "ClientVPN Endpoint resource. EndpointId:
    cvpn-endpoint-0abc" — so the id is recoverable but only by looking for it.
    """
    found = []
    for token in description.replace(":", " ").replace(",", " ").split():
        if any(
            token.startswith(prefix)
            for prefix in ("cvpn-", "nat-", "eni-", "i-", "app/", "net/")
        ):
            found.append(token)
    return tuple(found)


def _unit_cost(store, usage_fragment: str, region: str) -> float | None:
    """One unit of this charge a month, at the account's own rate."""
    from cloudlens.ingest.cur import LINES

    rows = store.rows(
        f"""
        SELECT SUM(net_amortized_cost), SUM(usage_amount)
        FROM {LINES}
        WHERE usage_type LIKE ?
          AND usage_amount > 0
          AND (region = ? OR region IS NULL OR region = '')
        """,
        [f"%{usage_fragment}%", region],
    )
    if not rows:
        return None
    cost, quantity = rows[0]
    if not cost or not quantity or quantity <= 0:
        return None
    # Address-hours to address-months: the bill counts hours, a person counts
    # a monthly figure.
    #
    # No division by months. Cost and quantity are both summed over the same
    # periods, so their ratio is already a rate per hour and dividing again
    # scaled every attached charge down by however many months the bill
    # covered — four, on the account this was found on.
    return float(cost) / float(quantity) * 730.0


def find(
    store,
    resource_id: str,
    region: str,
    *,
    profile: str | None = None,
    months: int = 1,
) -> list[Attached]:
    """Charges that end when this resource does.

    Returns an empty list when nothing is attached or nothing can be priced —
    never a guess. An unpriced attachment is worse than a missing one, because
    it inflates a figure the whole report is meant to make trustworthy.
    """
    if not resource_id:
        return []

    import boto3

    try:
        session = boto3.Session(profile_name=profile) if profile else boto3.Session()
    except Exception:
        return []

    out: list[Attached] = []
    held = _addresses_by_owner(session, region).get(resource_id, 0)
    if held:
        per_address = _unit_cost(store, IPV4_USAGE_TYPE, region)
        if per_address:
            out.append(
                Attached(
                    what=f"{held} public IPv4 address(es)",
                    monthly_cost=per_address * held,
                    detail=(
                        f"AWS charges for every public IPv4 address; these sit "
                        f"on this resource's own network interfaces and go with "
                        f"it — ${per_address:,.2f} each a month"
                    ),
                )
            )

    if resource_id.startswith("i-"):
        out.extend(_volumes(session, store, resource_id, region, months))
    return out


def _volumes(session, store, instance: str, region: str, months: int) -> list[Attached]:
    """EBS volumes that delete with the instance.

    Only those marked DeleteOnTermination. A volume that survives termination
    is not part of this saving — it keeps costing exactly what it did.
    """
    try:
        volumes = (
            session.client("ec2", region_name=region)
            .describe_volumes(
                Filters=[{"Name": "attachment.instance-id", "Values": [instance]}]
            ).get("Volumes", [])
        )
    except Exception:
        return []

    gigabytes = sum(
        volume.get("Size", 0)
        for volume in volumes
        if any(
            attachment.get("DeleteOnTermination")
            for attachment in volume.get("Attachments", [])
        )
    )
    if not gigabytes:
        return []

    from cloudlens.ingest.cur import LINES

    rows = store.rows(
        f"""
        SELECT SUM(net_amortized_cost), SUM(usage_amount)
        FROM {LINES}
        WHERE usage_type LIKE '%EBS:VolumeUsage%'
          AND usage_amount > 0
          AND (region = ? OR region IS NULL OR region = '')
        """,
        [region],
    )
    if not rows or not rows[0][0] or not rows[0][1]:
        return []

    # Already $/GB-month: the ratio of two sums over the same periods.
    per_gb = float(rows[0][0]) / float(rows[0][1])
    return [
        Attached(
            what=f"{gigabytes} GB of attached EBS",
            monthly_cost=per_gb * gigabytes,
            detail=(
                "Volumes marked delete-on-termination, so they go with the "
                "instance. Any volume set to survive it is excluded — that one "
                "keeps costing what it always did."
            ),
        )
    ]


def _client_vpn_endpoints(profile: str | None, regions: tuple[str, ...]):
    """Client VPN endpoint ids, because the bill never names them.

    A rule reading Cost Explorer has no resource id to group by and falls back
    to a placeholder, so the finding cannot say which endpoint it means. The
    addresses are still attached to something, and the API knows what.
    """
    import boto3

    found = []
    for region in regions:
        try:
            session = (
                boto3.Session(profile_name=profile) if profile else boto3.Session()
            )
            endpoints = (
                session.client("ec2", region_name=region)
                .describe_client_vpn_endpoints().get("ClientVpnEndpoints", [])
            )
        except Exception:
            continue
        found.extend(
            (endpoint["ClientVpnEndpointId"], region)
            for endpoint in endpoints
            if endpoint.get("Status", {}).get("Code") != "deleted"
        )
    return found


def apply_to(
    findings, store, *, profile: str | None = None, months: int = 1,
    regions: tuple[str, ...] = (),
):
    """Fold attached charges into the findings that will remove them."""
    from cloudlens.cli import PLACEHOLDER_IDS

    # Only findings whose remedy is removal. Resizing an instance keeps its
    # volumes and its address, so adding them would invent a saving.
    removes = {
        "client-vpn-no-connections",
        "idle-network-infrastructure",
        "resource-with-no-activity",
        "service-with-no-activity",
    }

    from dataclasses import replace

    search = regions or ("us-east-1",)
    out = []
    for finding in findings:
        attached = []
        named = (
            finding.resource_id
            and finding.resource_id not in PLACEHOLDER_IDS
        )

        if finding.rule_id in removes and named:
            # A finding with a region knows where to look; one without has to
            # be searched for, because Cost Explorer records no region either.
            for region in ([finding.region] if finding.region else search):
                attached = find(
                    store, finding.resource_id, region,
                    profile=profile, months=months,
                )
                if attached:
                    break
        elif finding.rule_id == "client-vpn-no-connections":
            for endpoint, region in _client_vpn_endpoints(profile, search):
                attached += find(
                    store, endpoint, region, profile=profile, months=months
                )

        extra = sum(item.monthly_cost for item in attached)
        if extra <= 0:
            out.append(finding)
            continue

        # Findings are frozen on purpose — an analyser must not be able to
        # rewrite another's numbers in place. This builds a new one.
        out.append(replace(
            finding,
            monthly_saving=finding.monthly_saving + extra,
            evidence=list(finding.evidence) + [
                f"Plus ${extra:,.2f}/month that goes with it: "
                + "; ".join(f"{item.what} — {item.detail}" for item in attached)
            ],
        ))
    return out
