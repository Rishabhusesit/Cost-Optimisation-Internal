"""VPC flow log ingest.

Every cost tool prices the *nodes* — the instances, the volumes, the databases.
Almost nobody prices the *edges*, and network charges are the single biggest
cause of surprise AWS bills. Cross-AZ traffic is billed on both the sending and
the receiving side, so each gigabyte crossing a zone boundary is charged twice,
buried in a usage type nobody opens.

Flow logs are where the edges become visible. Two extended fields do most of
the work:

  pkt-dst-aws-service   names the AWS service traffic went to (S3, DYNAMODB...)
  flow-direction        ingress or egress

Neither is in the default format, so a customer may have flow logs enabled and
still be missing what we need. That is a capability gap to report, not to work
around — and we never enable logging on someone's behalf, because adding cost
to a cost tool is indefensible.

Flow logs are also enormous. They are read in place from parquet or gzipped
text, never copied, and the caller can sample.
"""

from __future__ import annotations

import gzip
from dataclasses import dataclass
from pathlib import Path

from cloudlens.store import Store

TABLE = "flow_logs"

# The default format. Anything beyond this is opt-in when the log is created.
DEFAULT_FIELDS = (
    "version", "account-id", "interface-id", "srcaddr", "dstaddr", "srcport",
    "dstport", "protocol", "packets", "bytes", "start", "end", "action",
    "log-status",
)

# Fields we need for edge costing, and what their absence prevents.
REQUIRED_FOR_SERVICE_EDGES = "pkt-dst-aws-service"
REQUIRED_FOR_DIRECTION = "flow-direction"
REQUIRED_FOR_CROSS_AZ = "az-id"


@dataclass(frozen=True)
class FlowLogs:
    row_count: int
    fields: list[str]
    source: str
    sampled: bool = False

    def has(self, field: str) -> bool:
        return field in self.fields

    @property
    def supports_service_edges(self) -> bool:
        """Whether we can attribute traffic to a destination AWS service."""
        return self.has(REQUIRED_FOR_SERVICE_EDGES)

    @property
    def supports_cross_az(self) -> bool:
        return self.has(REQUIRED_FOR_CROSS_AZ)

    @property
    def missing_fields(self) -> list[str]:
        wanted = (
            REQUIRED_FOR_SERVICE_EDGES,
            REQUIRED_FOR_DIRECTION,
            REQUIRED_FOR_CROSS_AZ,
        )
        return [f for f in wanted if not self.has(f)]


def ingest(
    store: Store, source: str | Path, *, sample_fraction: float | None = None
) -> FlowLogs:
    """Register flow logs as `flow_logs`, normalising field names."""
    source = str(source)
    is_parquet = _looks_like_parquet(source)

    if is_parquet:
        scan = f"read_parquet('{_quote(source)}', union_by_name=true)"
    else:
        # Plain-text flow logs carry a header naming the fields, which is the
        # only reliable way to know the format that was configured.
        scan = (
            f"read_csv('{_quote(source)}', delim=' ', header=true, "
            "union_by_name=true, all_varchar=true, sample_size=-1)"
        )

    store.sql(f"CREATE OR REPLACE VIEW flow_raw AS SELECT * FROM {scan}")
    raw_fields = store.columns("flow_raw")

    # Parquet exports use underscores, text logs use hyphens. Normalise to
    # hyphens so downstream SQL is written one way.
    renames = {name: name.replace("_", "-").lower() for name in raw_fields}
    projection = ", ".join(
        f'"{original}" AS "{normalised}"' for original, normalised in renames.items()
    )

    where = ""
    sampled = False
    if sample_fraction and 0 < sample_fraction < 1:
        # Sample on a hash of the row's own content, not its position. A row
        # id would not exist on a view over read_csv, and would in any case
        # make the sample depend on file ordering — so two runs over the same
        # data delivered in a different order would disagree.
        row_key = "CONCAT_WS('|', " + ", ".join(
            f'CAST("{name}" AS VARCHAR)' for name in raw_fields
        ) + ")"
        where = f" WHERE hash({row_key}) % 1000 < {int(sample_fraction * 1000)}"
        sampled = True

    store.sql(
        f"CREATE OR REPLACE VIEW {TABLE} AS SELECT {projection} FROM flow_raw{where}"
    )

    fields = sorted(renames.values())
    row_count = store.scalar(f"SELECT COUNT(*) FROM {TABLE}") or 0
    return FlowLogs(
        row_count=row_count, fields=fields, source=source, sampled=sampled
    )


def _looks_like_parquet(source: str) -> bool:
    lowered = source.lower()
    if lowered.endswith((".parquet", ".pq")):
        return True
    if lowered.endswith((".gz", ".log", ".txt", ".csv")):
        return False

    path = Path(source)
    if path.is_dir():
        return next(path.rglob("*.parquet"), None) is not None
    if path.is_file():
        try:
            with path.open("rb") as handle:
                return handle.read(4) == b"PAR1"
        except OSError:
            return False
    return False


def _quote(value: str) -> str:
    return value.replace("'", "''")


def read_text_header(path: str | Path) -> list[str]:
    """The field list from a plain-text flow log, without loading the file."""
    path = Path(path)
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt") as handle:
        return handle.readline().strip().split()
