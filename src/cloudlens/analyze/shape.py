"""Usage shape, from the bill alone.

Almost every cost tool treats the CUR as a ledger — a pile of amounts to sum.
But an hourly CUR is a *time series*: one row per resource per hour. That means
the bill already contains the usage profile, and nobody has to enable CloudWatch,
install an agent, or grant a describe permission to see it.

Two things fall out of that, and both are ordinarily attributed to telemetry:

  **Uptime.** A stopped EC2 instance emits no BoxUsage row. So hours billed
  divided by hours in the period *is* uptime, straight from the invoice.

  **Activity shape.** `usage_start` gives day-of-week and hour, so a 168-cell
  weekly profile can be built per resource. A NAT gateway billed for every hour
  of the week whose bytes only move on weekday afternoons is visible in the bill
  itself.

That matters commercially: source code access is a hard ask on a first
engagement, and this needs none of it. The comparison it makes — hours a
resource is *billed for existing* against hours it shows *any activity* — is
also the honest one, because it never claims a resource is unneeded, only that
it is provisioned far beyond when it does anything.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from cloudlens.analyze.findings import Confidence, Finding, Risk, WasteClass
from cloudlens.ingest.cur import LINES
from cloudlens.model.provenance import Attribution
from cloudlens.store import Store

HOURS_PER_WEEK = 168

# Usage types billed per hour of *existence*: the resource costs this whether or
# not anything uses it. These are what scheduling or deletion would save.
PROVISIONING_PATTERNS = (
    "BoxUsage",
    "InstanceUsage",
    "NatGateway-Hours",
    "LoadBalancerUsage",
    "NodeUsage",
    "ElasticIP:IdleAddress",
    "HeavyUsage",
)

# Usage types billed per unit of *work*: their presence is evidence something
# actually used the resource in that hour.
ACTIVITY_PATTERNS = (
    "DataTransfer",
    "NatGateway-Bytes",
    "LCUUsage",
    "Requests",
    "Invocations",
    "IOUsage",
    "ReadIOPS",
    "WriteIOPS",
)

# Below this, an "idle" hour is more likely noise than a genuine gap.
ACTIVITY_FLOOR = 1e-9

# A resource must show a clear majority of quiet hours before it is worth
# raising. Anything less is a normal traffic curve, not a schedulable window.
MIN_IDLE_FRACTION = 0.40

# Resources that can actually be stopped and started. Getting this wrong gives
# genuinely bad advice: a NAT gateway has no stopped state, so "schedule it off"
# is not a smaller version of the fix, it is impossible. For those the honest
# recommendation is a different one entirely.
STOPPABLE_PATTERNS = ("BoxUsage", "InstanceUsage", "NodeUsage")

# Tag key consumed by Instance Scheduler on AWS and most equivalents.
SCHEDULE_TAG = "Schedule"


def _is_stoppable(store: Store, resource_id: str) -> bool:
    hit = store.scalar(
        f"""
        SELECT 1 FROM {LINES}
        WHERE resource_id = ?
          AND ({_like("usage_type", STOPPABLE_PATTERNS)})
        LIMIT 1
        """,
        [resource_id],
    )
    return bool(hit)


def _window_expression(profile: "Profile") -> str | None:
    """The observed active window, as a schedule a human can read."""
    window = profile.busiest_window()
    days = profile.active_weekdays()
    if not window:
        return None
    span = "mon-fri" if days == [1, 2, 3, 4, 5] else "custom"
    return f"{span}:{window[0]:02d}00-{window[1] + 1:02d}00-utc"


def _like(column: str, patterns: tuple[str, ...]) -> str:
    return " OR ".join(f"{column} LIKE '%{p}%'" for p in patterns)


@dataclass(frozen=True)
class Profile:
    """One resource's weekly rhythm, derived from the bill."""

    resource_id: str
    product_code: str | None
    provisioned_hours: float
    provisioned_cost: float
    active_hours: int
    observed_hours: int
    # (day_of_week, hour) -> activity in that cell, summed across weeks
    cells: dict[tuple[int, int], float] = field(default_factory=dict)

    @property
    def idle_hours(self) -> int:
        return max(self.observed_hours - self.active_hours, 0)

    @property
    def idle_fraction(self) -> float:
        return self.idle_hours / self.observed_hours if self.observed_hours else 0.0

    @property
    def quiet_cells(self) -> int:
        """Hours of the week that never showed activity in any observed week."""
        return HOURS_PER_WEEK - sum(1 for value in self.cells.values() if value > ACTIVITY_FLOOR)

    def busiest_window(self) -> tuple[int, int] | None:
        """(first_hour, last_hour) of the day when activity actually happens."""
        hours = sorted(
            {hour for (_, hour), value in self.cells.items() if value > ACTIVITY_FLOOR}
        )
        return (hours[0], hours[-1]) if hours else None

    def active_weekdays(self) -> list[int]:
        return sorted(
            {day for (day, _), value in self.cells.items() if value > ACTIVITY_FLOOR}
        )


def profiles(store: Store, *, min_cost: float = 1.0) -> list[Profile]:
    """Build a weekly profile for every resource with both signals."""
    provisioning = _like("usage_type", PROVISIONING_PATTERNS)
    activity = _like("usage_type", ACTIVITY_PATTERNS)

    rows = store.rows(
        f"""
        WITH provisioned AS (
            SELECT resource_id,
                   MAX(product_code)     AS product_code,
                   SUM(usage_amount)     AS hours,
                   SUM(net_amortized_cost) AS cost
            FROM {LINES}
            WHERE ({provisioning}) AND resource_id IS NOT NULL AND resource_id <> ''
            GROUP BY resource_id
        ),
        active AS (
            SELECT resource_id,
                   COUNT(DISTINCT date_trunc('hour', usage_start)) AS active_hours
            FROM {LINES}
            WHERE ({activity})
              AND usage_amount > {ACTIVITY_FLOOR}
              AND resource_id IS NOT NULL AND resource_id <> ''
            GROUP BY resource_id
        ),
        observed AS (
            SELECT resource_id,
                   COUNT(DISTINCT date_trunc('hour', usage_start)) AS observed_hours
            FROM {LINES}
            WHERE resource_id IS NOT NULL AND resource_id <> ''
            GROUP BY resource_id
        )
        SELECT p.resource_id, p.product_code, p.hours, p.cost,
               COALESCE(a.active_hours, 0), COALESCE(o.observed_hours, 0)
        FROM provisioned p
        LEFT JOIN active a   USING (resource_id)
        LEFT JOIN observed o USING (resource_id)
        WHERE p.cost >= {min_cost}
        ORDER BY p.cost DESC
        """
    )

    out = []
    for resource_id, product_code, hours, cost, active_hours, observed_hours in rows:
        out.append(
            Profile(
                resource_id=resource_id,
                product_code=product_code,
                provisioned_hours=hours or 0.0,
                provisioned_cost=cost or 0.0,
                active_hours=int(active_hours or 0),
                observed_hours=int(observed_hours or 0),
                cells=_cells(store, resource_id),
            )
        )
    return out


def _cells(store: Store, resource_id: str) -> dict[tuple[int, int], float]:
    """The 168-cell weekly activity profile for one resource."""
    activity = _like("usage_type", ACTIVITY_PATTERNS)
    rows = store.rows(
        f"""
        SELECT CAST(EXTRACT(dow  FROM usage_start) AS INTEGER) AS day,
               CAST(EXTRACT(hour FROM usage_start) AS INTEGER) AS hour,
               SUM(usage_amount)
        FROM {LINES}
        WHERE ({activity})
          AND resource_id = ?
          AND usage_start IS NOT NULL
        GROUP BY 1, 2
        """,
        [resource_id],
    )
    return {(day, hour): value or 0.0 for day, hour, value in rows}


def schedulable(
    store: Store,
    *,
    attributions: list[Attribution] | None = None,
    months: int = 1,
    min_saving: float = 1.0,
) -> list[Finding]:
    """Resources provisioned around the clock that only work part of it."""
    owners = {a.resource.resource_id: a for a in (attributions or [])}
    findings = []

    for index, profile in enumerate(profiles(store), start=1):
        # Absence of activity line items means we cannot see the shape, not
        # that the resource is idle. An RDS instance emits no per-hour activity
        # usage type at all; calling it 100% idle would be a confident lie.
        if profile.active_hours == 0 or not profile.cells:
            continue
        if profile.idle_fraction < MIN_IDLE_FRACTION:
            continue

        # The saving is the provisioned cost of the idle hours. Bounded, not
        # measured: quiet is not the same as unneeded, and only the owner knows
        # whether this is a standby path or a forgotten one.
        saving = (profile.provisioned_cost * profile.idle_fraction) / max(months, 1)
        if saving < min_saving:
            continue

        window = profile.busiest_window()
        days = profile.active_weekdays()
        attribution = owners.get(profile.resource_id)
        stoppable = _is_stoppable(store, profile.resource_id)
        schedule = _window_expression(profile)

        evidence = [
            f"Billed for {profile.provisioned_hours:,.0f} hours but showed "
            f"activity in only {profile.active_hours:,} of "
            f"{profile.observed_hours:,} observed hours "
            f"({profile.idle_fraction * 100:.0f}% idle)",
            f"{profile.quiet_cells} of 168 hours in the week never showed any "
            "activity across the period",
        ]
        if window:
            evidence.append(
                f"Activity is confined to {window[0]:02d}:00-{window[1]:02d}:59 UTC"
                + (f" on {_day_names(days)}" if len(days) < 7 else "")
            )
        evidence.append(
            "Derived from the hourly bill alone — no CloudWatch, no agent and "
            "no describe permission were needed"
        )

        if stoppable:
            fix_text = (
                f"Tag it `{SCHEDULE_TAG} = {schedule}` and let Instance "
                "Scheduler stop it outside the active window."
                if schedule
                else "Schedule it off outside the active window."
            )
            blast_radius = (
                "Anything reaching this resource while it is stopped fails. "
                "Widen the window before narrowing it."
            )
            rollback = "Remove the tag. The resource returns to running continuously."
            failure = (
                "Quiet is not the same as unneeded. A disaster-recovery standby, "
                "a quarterly batch job or a failover path can be silent for weeks "
                "and still be essential. Note also that a stopped RDS instance "
                "restarts itself after seven days, so scheduling it needs the "
                "stop reapplied rather than set once."
            )
            patch = (
                {"kind": "tag", "key": SCHEDULE_TAG, "value": schedule}
                if schedule
                else None
            )
        else:
            # No stopped state exists for this resource type.
            fix_text = (
                "This resource type cannot be stopped and started, so it cannot "
                "be scheduled. Either delete it and recreate it when needed, or "
                "consolidate its work onto a shared resource that stays busy."
            )
            blast_radius = (
                "Deleting it removes the path entirely; everything depending on "
                "it loses that route until a replacement exists."
            )
            rollback = "Recreate the resource, though its address will change."
            failure = (
                "Quiet is not the same as unneeded — a rarely-used egress path "
                "or a failover route can be silent for weeks and still matter."
            )
            patch = None

        findings.append(
            Finding(
                id=f"schedulable-{index:03d}",
                rule_id="provisioned-beyond-use",
                title=(
                    "Provisioned around the clock, active only part of it"
                    if stoppable
                    else "Provisioned around the clock but rarely used, and cannot be scheduled"
                ),
                waste_class=WasteClass.INTENT,
                monthly_saving=saving,
                confidence=Confidence.BOUNDED,
                risk=Risk.MEDIUM,
                evidence=evidence,
                blast_radius=blast_radius,
                rollback=rollback,
                failure_statement=failure,
                fix=fix_text,
                resource_id=profile.resource_id,
                lens="AWS Well-Architected Framework",
                best_practice="COST09-BP02",
                owner=attribution.owner if attribution else None,
                team=attribution.team if attribution else None,
                code_path=attribution.code_path if attribution else None,
                code_line=attribution.code_line if attribution else None,
                detail={
                    "resource_id": profile.resource_id,
                    "idle_fraction": profile.idle_fraction,
                    "active_hours": profile.active_hours,
                    "observed_hours": profile.observed_hours,
                    "quiet_cells": profile.quiet_cells,
                    "schedule": schedule or "",
                    "stoppable": stoppable,
                    **({"_patch": patch} if patch else {}),
                },
            )
        )
    return findings


_DAY_NAMES = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")


def _day_names(days: list[int]) -> str:
    names = [_DAY_NAMES[d] for d in days if 0 <= d < 7]
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


def render_heatmap(profile: Profile) -> str:
    """The weekly rhythm as text — the shape is the argument."""
    peak = max(profile.cells.values(), default=0.0)
    lines = ["      00              06              12              18      "]
    for day in range(7):
        row = "".join(
            _block(profile.cells.get((day, hour), 0.0), peak) for hour in range(24)
        )
        lines.append(f"{_DAY_NAMES[day][:3]}  {row}")
    return "\n".join(lines)


def _block(value: float, peak: float) -> str:
    if value <= ACTIVITY_FLOOR:
        return "·"
    if peak <= 0:
        return "·"
    ratio = value / peak
    return "░" if ratio < 0.34 else "▒" if ratio < 0.67 else "█"
