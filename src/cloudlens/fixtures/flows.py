"""Synthetic VPC flow logs with a known, plantable edge cost.

Two formats, because both appear in the wild and they name fields differently:
plain text carries a header line, parquet uses underscores.

The planted finding: 40 GB reaching S3 through a NAT gateway, which a free
gateway endpoint would carry. Also present is traffic that must *not* be
flagged — rejected flows, and traffic to a service with no gateway endpoint.
"""

from __future__ import annotations

import gzip
from pathlib import Path

# Extended format: the two fields that make edge costing possible are
# pkt-dst-aws-service and flow-direction, neither of which is in the default.
FIELDS = (
    "version account-id interface-id srcaddr dstaddr srcport dstport protocol "
    "packets bytes start end action log-status vpc-id subnet-id az-id "
    "flow-direction pkt-dst-aws-service"
)

_GB = 1024**3

# (interface, dst service, bytes, action) — 40 GB to S3 via NAT is the finding.
_ROWS = [
    ("nat-0idle99", "S3", 1000 * _GB, "ACCEPT"),
    ("nat-0idle99", "S3", 3000 * _GB, "ACCEPT"),
    ("nat-0idle99", "DYNAMODB", 600 * _GB, "ACCEPT"),
    # Blocked traffic costs nothing and must not be counted.
    ("nat-0idle99", "S3", 5000 * _GB, "REJECT"),
    # No gateway endpoint exists for these, so they are not a finding.
    ("nat-0idle99", "KINESIS", 2000 * _GB, "ACCEPT"),
    # Already reaching S3 without touching a NAT gateway: not a finding, and
    # the reason the query must restrict itself to NAT interfaces.
    ("eni-0app0001", "S3", 4000 * _GB, "ACCEPT"),
]


def _line(interface: str, service: str, size: int, action: str) -> str:
    return (
        f"5 444455556666 {interface} 10.0.1.10 52.216.0.1 45678 443 6 "
        f"{max(size // 1400, 1)} {size} 1780000000 1780003600 {action} OK "
        f"vpc-0abc subnet-0def use1-az1 egress {service}"
    )


def generate_text(path: str | Path) -> Path:
    """Gzipped plain text, as delivered to S3."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join([FIELDS, *[_line(*row) for row in _ROWS]]) + "\n"
    with gzip.open(path, "wt") as handle:
        handle.write(body)
    return path


def generate_parquet(path: str | Path) -> Path:
    """Parquet, as delivered by Data Exports — underscored field names."""
    import duckdb

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    columns = [f.replace("-", "_") for f in FIELDS.split()]

    con = duckdb.connect()
    try:
        con.execute(
            "CREATE TABLE flows ("
            + ", ".join(f'"{c}" VARCHAR' for c in columns)
            + ")"
        )
        con.executemany(
            f"INSERT INTO flows VALUES ({', '.join('?' for _ in columns)})",
            [_line(*row).split() for row in _ROWS],
        )
        con.execute(f"COPY (SELECT * FROM flows) TO '{path}' (FORMAT PARQUET)")
    finally:
        con.close()
    return path


# Ground truth: only accepted traffic to gateway-endpoint services counts.
PLANTED_S3_GB = 4000.0
PLANTED_DYNAMODB_GB = 600.0
# Traffic that must never be counted: rejected, non-gateway services, and
# anything not traversing a NAT gateway.
DECOY_GB = 5000.0 + 2000.0 + 4000.0
