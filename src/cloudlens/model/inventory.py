"""Resource inventory, derived from the CUR alone.

A resource that appears on the bill is real by definition. That makes the CUR
the one inventory source needing no API access, no enabled service, and no
permission beyond reading the report — and anything on the bill but absent from
Config/Resource Explorer is itself a finding.

First-seen date is a free creation-time proxy: the earliest usage hour we have
for a resource id. It is a lower bound (the CUR window may start after the
resource was created), which is exactly the direction that keeps us honest —
we may understate age, never overstate it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from cloudlens.ingest.cur import LINES
from cloudlens.schema import CurSchema
from cloudlens.store import Store

TABLE = "inventory"


@dataclass(frozen=True)
class Resource:
    resource_id: str
    product_code: str | None
    region: str | None
    instance_type: str | None
    usage_account_id: str | None
    net_amortized_cost: float
    first_seen: datetime | None
    last_seen: datetime | None
    tags: dict[str, str] = field(default_factory=dict)

    @property
    def aws_tags(self) -> dict[str, str]:
        return {k: v for k, v in self.tags.items() if k.startswith("aws:")}

    @property
    def user_tags(self) -> dict[str, str]:
        return {k: v for k, v in self.tags.items() if not k.startswith("aws:")}


def build(
    store: Store, schema: CurSchema, *, billing_period: str | None = None
) -> list[Resource]:
    """One row per billed resource, with spend, lifespan and tags."""
    tag_keys = sorted(schema.tag_columns)
    # Tags are projected into cur_lines at ingest as "tag:<key>"; a resource's
    # tag can appear on some line items and not others, so take any non-null.
    tag_selects = "".join(f', MAX("tag:{key}")' for key in tag_keys)

    where = ["resource_id IS NOT NULL", "resource_id <> ''"]
    params: list = []
    if billing_period:
        where.append("billing_period = ?")
        params.append(billing_period)

    rows = store.rows(
        f"""
        SELECT
            resource_id,
            MAX(product_code),
            MAX(region),
            MAX(instance_type),
            MAX(usage_account_id),
            SUM(net_amortized_cost)  AS net_amortized_cost,
            MIN(usage_start),
            MAX(usage_start){tag_selects}
        FROM {LINES}
        WHERE {' AND '.join(where)}
        GROUP BY resource_id
        ORDER BY net_amortized_cost DESC
        """,
        params,
    )

    resources = []
    for row in rows:
        tags = {
            key: value
            for key, value in zip(tag_keys, row[8:])
            if value not in (None, "")
        }
        resources.append(
            Resource(
                resource_id=row[0],
                product_code=row[1],
                region=row[2],
                instance_type=row[3],
                usage_account_id=row[4],
                net_amortized_cost=row[5] or 0.0,
                first_seen=row[6],
                last_seen=row[7],
                tags=tags,
            )
        )
    return resources


def unattributed_spend(store: Store) -> float:
    """Spend on line items that carry no resource id at all.

    Per-request services and data transfer often emit no resource-level detail,
    so this can never reach zero. It is reported as an explicit unallocated
    pool rather than split by a guess.
    """
    return (
        store.scalar(
            f"""
            SELECT SUM(net_amortized_cost) FROM {LINES}
            WHERE resource_id IS NULL OR resource_id = ''
            """
        )
        or 0.0
    )
