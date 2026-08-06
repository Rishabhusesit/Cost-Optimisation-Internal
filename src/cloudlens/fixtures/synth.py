"""Synthetic CUR generator with known ground truth.

We cannot build the accuracy engine against a hypothetical account, and we do
not have a real CUR yet. This produces a small but structurally realistic CUR
containing every line item type that breaks naive implementations:

  - Savings Plan covered usage + recurring fee + negation  (double-count trap)
  - RI discounted usage + RIFee with an unused portion
  - an EDP discount, so net_* < unblended  (list-price trap)
  - Tax, Credit and Refund rows that must not pollute the rate card

Ground truth is returned alongside, so tests assert against known answers
rather than against whatever the code happens to produce. This is also the
seed of FinOpsBench (DESIGN.md 15).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from cloudlens.schema import COLUMNS, Dialect

# Tag columns are per-account and so are not in the fixed COLUMNS map.
TAG_COLUMNS: dict[str, tuple[str, str]] = {
    "tag_asg": (
        "resourceTags/aws:autoscaling:groupName",
        "resource_tags_aws_autoscaling_group_name",
    ),
    "tag_owner": ("resourceTags/user:Owner", "resource_tags_user_owner"),
}

# A flat 16% enterprise discount, applied to every net_* column.
EDP_DISCOUNT = 0.16


@dataclass
class GroundTruth:
    """What the generated CUR provably contains."""

    invoice_totals: dict[str, float] = field(default_factory=dict)
    edp_discount: float = EDP_DISCOUNT
    # (product_code, usage_type) -> effective rate per unit
    effective_rates: dict[tuple[str, str], float] = field(default_factory=dict)
    net_amortized_totals: dict[str, float] = field(default_factory=dict)
    # rule id -> expected monthly saving, for benchmarking the rule engine
    planted_findings: dict[str, float] = field(default_factory=dict)


def _row(
    *,
    period: str,
    line_item_type: str,
    product_code: str,
    usage_type: str,
    usage_amount: float,
    unblended: float,
    region: str = "us-east-1",
    instance_type: str = "",
    resource_id: str = "",
    purchase_option: str = "",
    sp_effective: float = 0.0,
    sp_total_commitment: float = 0.0,
    sp_used_commitment: float = 0.0,
    ri_effective: float = 0.0,
    ri_arn: str = "",
    ri_unused_upfront: float = 0.0,
    ri_unused_recurring: float = 0.0,
    tag_asg: str = "",
    tag_owner: str = "",
    discountable: bool = True,
) -> dict:
    """One CUR line.

    net_* columns carry the EDP discount when `discountable`. Credits, refunds
    and tax are applied *after* rate discounts in a real bill, so for those the
    net and gross figures are equal — which is what makes them poisonous to a
    naive discount calculation.
    """
    keep = (1.0 - EDP_DISCOUNT) if discountable else 1.0
    return {
        "billing_period": f"{period}-01T00:00:00Z",
        "payer_account_id": "111122223333",
        "usage_account_id": "444455556666",
        "invoice_id": f"INV-{period.replace('-', '')}",
        "line_item_type": line_item_type,
        "product_code": product_code,
        "usage_type": usage_type,
        "operation": "RunInstances" if product_code == "AmazonEC2" else "",
        "resource_id": resource_id,
        "usage_start": f"{period}-15T00:00:00Z",
        "region": region,
        "instance_type": instance_type,
        "purchase_option": purchase_option,
        "usage_amount": usage_amount,
        "unblended_cost": unblended,
        "net_unblended_cost": unblended * keep,
        "sp_effective_cost": sp_effective,
        "sp_net_effective_cost": sp_effective * keep,
        "sp_total_commitment": sp_total_commitment,
        "sp_used_commitment": sp_used_commitment,
        "ri_effective_cost": ri_effective,
        "ri_net_effective_cost": ri_effective * keep,
        "ri_arn": ri_arn,
        "ri_unused_amort_upfront": ri_unused_upfront,
        "ri_unused_recurring": ri_unused_recurring,
        "ri_net_unused_amort_upfront": ri_unused_upfront * keep,
        "ri_net_unused_recurring": ri_unused_recurring * keep,
        "pricing_term": "OnDemand" if line_item_type == "Usage" else "",
        "tag_asg": tag_asg,
        "tag_owner": tag_owner,
    }


# Real CURs emit one line per resource per hour/day, not one per month. Daily
# granularity keeps the fixture small while still exercising the aggregation
# and confidence paths the way real data does.
DAYS_PER_PERIOD = 30

_SPLIT_FIELDS = (
    "usage_amount",
    "unblended_cost",
    "net_unblended_cost",
    "sp_effective_cost",
    "sp_net_effective_cost",
    "ri_effective_cost",
    "ri_net_effective_cost",
)


def _daily(row: dict, period: str, days: int = DAYS_PER_PERIOD) -> list[dict]:
    """Split a monthly row into `days` daily rows. Totals are unchanged."""
    out = []
    for day in range(1, days + 1):
        copy = dict(row)
        for field_name in _SPLIT_FIELDS:
            copy[field_name] = row[field_name] / days
        copy["usage_start"] = f"{period}-{day:02d}T00:00:00Z"
        out.append(copy)
    return out


def _shaped_rows(period: str) -> list[dict]:
    """A resource provisioned 24/7 whose work happens only in business hours.

    Emitted hourly, because that is the granularity a real CUR uses and the
    granularity the shape analysis depends on. The NAT gateway is billed for
    every hour of the month; its bytes move only on weekday afternoons.
    """
    import calendar
    from datetime import date

    year, month = int(period[:4]), int(period[5:7])
    days = calendar.monthrange(year, month)[1]
    rows: list[dict] = []

    for day in range(1, days + 1):
        weekday = date(year, month, day).weekday()  # 0 = Monday
        for hour in range(24):
            stamp = f"{period}-{day:02d}T{hour:02d}:00:00Z"

            # Billed for existing, every hour without exception.
            provisioned = _row(
                period=period,
                line_item_type="Usage",
                product_code="AmazonEC2",
                usage_type="NatGateway-Hours",
                resource_id="nat-0shaped1",
                usage_amount=1.0,
                unblended=0.045,
            )
            provisioned["usage_start"] = stamp
            rows.append(provisioned)

            # An EC2 instance with the same rhythm. Unlike a NAT gateway this
            # one *can* be stopped, so it exercises the schedule-tag patch.
            worker = _row(
                period=period,
                line_item_type="Usage",
                product_code="AmazonEC2",
                usage_type="BoxUsage:t3.large",
                instance_type="t3.large",
                resource_id="i-0uatworker",
                usage_amount=1.0,
                unblended=0.0832,
            )
            worker["usage_start"] = stamp
            rows.append(worker)

            # Actually used only 09:00-17:59 on weekdays.
            if weekday < 5 and 9 <= hour < 18:
                worker_traffic = _row(
                    period=period,
                    line_item_type="Usage",
                    product_code="AmazonEC2",
                    usage_type="DataTransfer-Out-Bytes",
                    resource_id="i-0uatworker",
                    usage_amount=3.0,
                    unblended=0.27,
                )
                worker_traffic["usage_start"] = stamp
                rows.append(worker_traffic)
                active = _row(
                    period=period,
                    line_item_type="Usage",
                    product_code="AmazonEC2",
                    usage_type="NatGateway-Bytes",
                    resource_id="nat-0shaped1",
                    usage_amount=12.0,
                    unblended=0.54,
                )
                active["usage_start"] = stamp
                rows.append(active)
    return rows


def _period_rows(period: str) -> list[dict]:
    """One month of activity covering every awkward line item type.

    Usage-bearing rows are emitted daily; fees, tax and credits stay monthly,
    which is how a real CUR behaves.
    """
    monthly = _monthly_rows(period)
    rows: list[dict] = []
    for row in monthly:
        if row["line_item_type"] in ("Usage", "SavingsPlanCoveredUsage", "DiscountedUsage"):
            rows.extend(_daily(row, period))
        else:
            rows.append(row)
    rows.extend(_shaped_rows(period))
    return rows


def _monthly_rows(period: str) -> list[dict]:
    return [
        # --- plain on-demand usage -------------------------------------
        _row(
            period=period,
            line_item_type="Usage",
            product_code="AmazonEC2",
            usage_type="BoxUsage:m5.xlarge",
            instance_type="m5.xlarge",
            resource_id="i-0aaa1111",
            purchase_option="On Demand",
            usage_amount=720.0,
            unblended=138.24,  # 720h * $0.192
        ),
        _row(
            period=period,
            line_item_type="Usage",
            product_code="AmazonS3",
            usage_type="TimedStorage-ByteHrs",
            resource_id="arn:aws:s3:::example-bucket",
            usage_amount=1000.0,
            unblended=23.0,
        ),
        # --- Savings Plan: the double-count trap -----------------------
        # Covered usage is billed $0 unblended; the cost lives in the SP
        # effective cost. Adding both is the classic CUR bug.
        _row(
            period=period,
            line_item_type="SavingsPlanCoveredUsage",
            product_code="AmazonEC2",
            usage_type="BoxUsage:c5.2xlarge",
            instance_type="c5.2xlarge",
            resource_id="i-0bbb2222",
            usage_amount=720.0,
            unblended=0.0,
            sp_effective=180.0,
            tag_asg="legacy-batch",
        ),
        _row(
            period=period,
            line_item_type="SavingsPlanRecurringFee",
            product_code="ComputeSavingsPlans",
            usage_type="ComputeSP:1yrNoUpfront",
            usage_amount=0.0,
            unblended=200.0,
            sp_total_commitment=200.0,
            sp_used_commitment=180.0,  # $20 of commitment went unused
        ),
        _row(
            period=period,
            line_item_type="SavingsPlanNegation",
            product_code="AmazonEC2",
            usage_type="BoxUsage:c5.2xlarge",
            usage_amount=0.0,
            unblended=-180.0,
        ),
        # --- Reserved Instance ----------------------------------------
        _row(
            period=period,
            line_item_type="DiscountedUsage",
            product_code="AmazonRDS",
            usage_type="InstanceUsage:db.r5.large",
            instance_type="db.r5.large",
            resource_id="db-prod-1",
            usage_amount=720.0,
            unblended=0.0,
            ri_effective=120.0,
            ri_arn="arn:aws:ec2:us-east-1:444455556666:reserved-instances/abc",
        ),
        _row(
            period=period,
            line_item_type="RIFee",
            product_code="AmazonRDS",
            usage_type="HeavyUsage:db.r5.large",
            usage_amount=0.0,
            unblended=130.0,
            ri_arn="arn:aws:ec2:us-east-1:444455556666:reserved-instances/abc",
            ri_unused_upfront=6.0,
            ri_unused_recurring=4.0,
        ),
        # --- planted waste, for the rule engine ------------------------
        # Each of these is a known finding with a known dollar value, which is
        # what makes this fixture a benchmark rather than just test data.
        _row(
            period=period,
            line_item_type="Usage",
            product_code="AmazonEC2",
            usage_type="ElasticIP:IdleAddress",
            resource_id="eipalloc-0idle01",
            usage_amount=720.0,
            unblended=3.60,  # 720h * $0.005
        ),
        _row(
            period=period,
            line_item_type="Usage",
            product_code="AmazonEC2",
            usage_type="EBS:VolumeUsage.gp2",
            resource_id="vol-0gp2legacy",
            usage_amount=500.0,
            unblended=50.0,  # 500 GB-month * $0.10
        ),
        _row(
            period=period,
            line_item_type="Usage",
            product_code="AmazonEC2",
            usage_type="NatGateway-Hours",
            resource_id="nat-0idle99",
            usage_amount=720.0,
            unblended=32.40,  # 720h * $0.045
        ),
        _row(
            period=period,
            line_item_type="Usage",
            product_code="AmazonEC2",
            usage_type="NatGateway-Bytes",
            resource_id="nat-0idle99",
            usage_amount=0.02,  # essentially nothing routed through it
            unblended=0.001,
        ),
        _row(
            period=period,
            line_item_type="Usage",
            product_code="AmazonEC2",
            usage_type="DataTransfer-Regional-Bytes",
            resource_id="i-0aaa1111",
            usage_amount=4000.0,
            unblended=80.0,  # 4 TB * $0.02 (billed both ends)
        ),
        # --- non-usage rows: must never reach the rate card ------------
        _row(
            period=period,
            line_item_type="Tax",
            discountable=False,
            product_code="",
            usage_type="Tax",
            usage_amount=0.0,
            unblended=18.5,
        ),
        _row(
            period=period,
            line_item_type="Credit",
            discountable=False,
            product_code="AmazonEC2",
            usage_type="BoxUsage:m5.xlarge",
            usage_amount=0.0,
            unblended=-25.0,
        ),
        _row(
            period=period,
            line_item_type="Refund",
            discountable=False,
            product_code="AmazonS3",
            usage_type="TimedStorage-ByteHrs",
            usage_amount=0.0,
            unblended=-3.0,
        ),
    ]


# Generation is deterministic, and the hourly rows make it slow enough to
# matter across a test suite that builds it a dozen times. Build once per
# (dialect, periods) and copy thereafter.
_CACHE: dict[tuple, tuple[Path, "GroundTruth"]] = {}


def generate(
    out_dir: str | Path,
    *,
    periods: tuple[str, ...] = ("2026-06", "2026-07"),
    dialect: Dialect = Dialect.V2,
) -> tuple[Path, GroundTruth]:
    """Write a synthetic CUR and return its path plus the ground truth."""
    import shutil

    key = (dialect, periods)
    out_dir = Path(out_dir)

    if key in _CACHE:
        cached_path, truth = _CACHE[key]
        if cached_path.is_file():
            out_dir.mkdir(parents=True, exist_ok=True)
            destination = out_dir / cached_path.name
            if destination.resolve() != cached_path.resolve():
                shutil.copy2(cached_path, destination)
            return destination, truth

    path, truth = _build(out_dir, periods=periods, dialect=dialect)
    _CACHE[key] = (path, truth)
    return path, truth


def _build(
    out_dir: Path,
    *,
    periods: tuple[str, ...],
    dialect: Dialect,
) -> tuple[Path, GroundTruth]:
    import duckdb

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"synthetic-cur-{dialect.value}.parquet"

    rows: list[dict] = []
    for period in periods:
        rows.extend(_period_rows(period))

    idx = 0 if dialect is Dialect.LEGACY else 1
    names = {**COLUMNS, **TAG_COLUMNS}
    renamed = [
        {names[k][idx]: v for k, v in row.items() if k in names} for row in rows
    ]

    con = duckdb.connect()
    try:
        _write_table(con, "synth_rows", renamed)
        con.execute(f"COPY (SELECT * FROM synth_rows) TO '{path}' (FORMAT PARQUET)")
    finally:
        con.close()

    keep = 1.0 - EDP_DISCOUNT
    truth = GroundTruth()
    for period in periods:
        period_rows = _period_rows(period)
        truth.invoice_totals[period] = round(
            sum(r["net_unblended_cost"] for r in period_rows), 6
        )
        truth.net_amortized_totals[period] = round(
            sum(_expected_amortized(r) for r in period_rows), 6
        )

    # Known effective rates (net amortized / usage), per unit.
    truth.effective_rates = {
        ("AmazonEC2", "BoxUsage:m5.xlarge"): (138.24 * keep) / 720.0,
        ("AmazonS3", "TimedStorage-ByteHrs"): (23.0 * keep) / 1000.0,
        ("AmazonEC2", "BoxUsage:c5.2xlarge"): (180.0 * keep) / 720.0,
        ("AmazonRDS", "InstanceUsage:db.r5.large"): (120.0 * keep) / 720.0,
    }
    keep_ = 1.0 - EDP_DISCOUNT
    truth.planted_findings = {
        "idle-elastic-ip": 3.60 * keep_,
        "gp2-to-gp3": 50.0 * keep_ * 0.20,
        "idle-nat-gateway": 32.40 * keep_,
        "cross-az-transfer": 80.0 * keep_,
        "s3-no-lifecycle": 23.0 * keep_ * 0.30,
    }
    return path, truth


def _expected_amortized(row: dict) -> float:
    """Ground-truth amortization, written independently of the SQL.

    Reads the net_* fields the row already carries rather than re-deriving the
    discount, so a row that is deliberately not discounted stays that way.
    """
    t = row["line_item_type"]
    if t == "SavingsPlanCoveredUsage":
        return row["sp_net_effective_cost"]
    if t == "SavingsPlanRecurringFee":
        return row["sp_total_commitment"] - row["sp_used_commitment"]
    if t in ("SavingsPlanNegation", "SavingsPlanUpfrontFee"):
        return 0.0
    if t == "DiscountedUsage":
        return row["ri_net_effective_cost"]
    if t == "RIFee":
        return row["ri_net_unused_amort_upfront"] + row["ri_net_unused_recurring"]
    if t == "Fee" and row.get("ri_arn"):
        return 0.0
    return row["net_unblended_cost"]


def _write_table(con, name: str, rows: list[dict]) -> None:
    """Create a typed table from row dicts and insert them.

    Deliberately avoids pandas/pyarrow — the tool ships with neither, and a
    fixture generator should not drag in a dependency the product doesn't need.
    """
    if not rows:
        raise ValueError("no rows to write")

    keys = list(rows[0].keys())
    types = {
        k: ("DOUBLE" if isinstance(rows[0][k], (int, float)) else "VARCHAR")
        for k in keys
    }
    cols = ", ".join(f'"{k}" {types[k]}' for k in keys)
    con.execute(f"CREATE TABLE {name} ({cols})")

    placeholders = ", ".join("?" for _ in keys)
    con.executemany(
        f"INSERT INTO {name} VALUES ({placeholders})",
        [[r.get(k) for k in keys] for r in rows],
    )
