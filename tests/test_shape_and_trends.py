"""Tests for usage-shape and trend analysis — the AWS-only intelligence.

These matter commercially as well as technically: source access is a hard ask on
a first engagement, and everything here is derived from the bill alone. No
CloudWatch, no agent, no describe permission, no repo.
"""

from __future__ import annotations

import duckdb
import pytest

from cloudlens.analyze import shape, trends
from cloudlens.analyze.findings import Confidence, Risk, WasteClass
from cloudlens.fixtures import synth
from cloudlens.ingest import cur
from cloudlens.store import Store


@pytest.fixture(scope="session")
def cur_path(tmp_path_factory):
    path, _ = synth.generate(tmp_path_factory.mktemp("shape"))
    return path


@pytest.fixture
def store(cur_path):
    with Store() as store:
        cur.ingest(store, str(cur_path))
        yield store


def _shaped(store):
    return next(p for p in shape.profiles(store) if p.resource_id == "nat-0shaped1")


# --- the weekly profile -----------------------------------------------


def test_profile_is_built_from_the_bill_alone(store):
    profile = _shaped(store)
    assert profile.provisioned_hours > 0
    assert profile.active_hours > 0
    assert profile.observed_hours >= profile.active_hours


def test_idle_fraction_matches_the_planted_shape(store):
    """Active 9 hours a day, 5 days a week: 45 of 168 weekly hours."""
    profile = _shaped(store)
    assert profile.idle_fraction == pytest.approx(1 - 45 / 168, abs=0.03)


def test_quiet_cells_count_the_weekly_gaps(store):
    profile = _shaped(store)
    assert profile.quiet_cells == 168 - 45


def test_busy_window_is_recovered(store):
    profile = _shaped(store)
    assert profile.busiest_window() == (9, 17)


def test_weekend_shows_no_activity(store):
    """Saturday and Sunday must be absent, not merely quieter."""
    profile = _shaped(store)
    weekdays = profile.active_weekdays()
    assert 0 not in weekdays  # Sunday
    assert 6 not in weekdays  # Saturday
    assert len(weekdays) == 5


def test_heatmap_renders_the_rhythm(store):
    rendered = shape.render_heatmap(_shaped(store))
    lines = rendered.splitlines()

    assert len(lines) == 8  # header plus seven days
    assert set(lines[1].split()[1]) == {"·"}  # Sunday entirely quiet
    assert "█" in lines[2]                    # Monday busy


# --- the finding ------------------------------------------------------


def test_schedulable_resource_is_found(store):
    findings = shape.schedulable(store, months=2)
    finding = next(f for f in findings if f.resource_id == "nat-0shaped1")

    assert finding.waste_class is WasteClass.INTENT
    assert finding.monthly_saving > 0


def test_saving_is_bounded_not_measured(store):
    """Quiet is not the same as unneeded, and the tier must say so."""
    finding = shape.schedulable(store, months=2)[0]

    assert finding.confidence is Confidence.BOUNDED
    assert finding.risk is Risk.MEDIUM
    assert "not the same as unneeded" in finding.failure_statement
    assert "disaster-recovery" in finding.failure_statement


def test_evidence_states_no_telemetry_was_needed(store):
    finding = shape.schedulable(store, months=2)[0]
    evidence = " ".join(finding.evidence)

    assert "no CloudWatch" in evidence
    assert "09:00-17:59" in evidence
    assert "Monday" in evidence and "Friday" in evidence


def test_always_busy_resources_are_not_flagged(tmp_path):
    """A resource used every hour has no schedulable window."""
    path = tmp_path / "busy.parquet"
    rows = []
    for day in range(1, 15):
        for hour in range(24):
            stamp = f"2026-07-{day:02d}T{hour:02d}:00:00Z"
            rows.append(("NatGateway-Hours", 1.0, 0.045, stamp))
            rows.append(("NatGateway-Bytes", 5.0, 0.20, stamp))

    con = duckdb.connect()
    con.execute(
        'CREATE TABLE t("bill_billing_period_start_date" VARCHAR, '
        '"line_item_line_item_type" VARCHAR, "line_item_product_code" VARCHAR, '
        '"line_item_usage_type" VARCHAR, "line_item_resource_id" VARCHAR, '
        '"line_item_usage_amount" DOUBLE, "line_item_unblended_cost" DOUBLE, '
        '"line_item_usage_start_date" VARCHAR)'
    )
    con.executemany(
        "INSERT INTO t VALUES ('2026-07-01T00:00:00Z','Usage','AmazonEC2',?,'nat-busy',?,?,?)",
        rows,
    )
    con.execute(f"COPY (SELECT * FROM t) TO '{path}' (FORMAT PARQUET)")
    con.close()

    with Store() as store:
        cur.ingest(store, str(path))
        assert shape.schedulable(store, months=1) == []


def test_no_activity_signal_is_not_treated_as_idle(store):
    """Absence of evidence is not evidence of idleness.

    An RDS instance emits InstanceUsage but no per-hour activity usage type, so
    its active_hours is zero. Reading that as "100% idle" would be a confident
    lie about a database that is serving traffic all day.
    """
    rds = next(p for p in shape.profiles(store) if p.resource_id == "db-prod-1")
    assert rds.active_hours == 0

    flagged = {f.resource_id for f in shape.schedulable(store, months=2)}
    assert "db-prod-1" not in flagged
    assert "nat-0shaped1" in flagged


# --- trends -----------------------------------------------------------


def test_monthly_totals_are_ordered(store):
    totals = trends.monthly_totals(store)
    assert [p for p, _ in totals] == ["2026-06", "2026-07"]
    assert all(amount > 0 for _, amount in totals)


def test_movers_name_what_changed(store):
    """A total that moved 8% is not actionable; the service that moved it is."""
    found = trends.movers(store, min_delta=0.01)
    assert found
    assert found == sorted(found, key=lambda m: abs(m.delta), reverse=True)
    assert "→" in found[0].describe()


def test_movers_can_group_by_usage_type(store):
    assert trends.movers(store, by="usage_type", min_delta=0.01)


def test_movers_reject_an_unknown_dimension(store):
    with pytest.raises(ValueError, match="Cannot group by"):
        trends.movers(store, by="; DROP TABLE cur_lines")


def test_flat_spend_produces_no_spikes(store):
    """The fixture is deliberately flat: a spike here would be a false positive."""
    assert trends.spikes(store) == []


def test_a_real_spike_is_caught(tmp_path):
    path = tmp_path / "spiky.parquet"
    rows = []
    for day in range(1, 21):
        # Steady $20/day, then one day at $600.
        cost = 600.0 if day == 20 else 20.0
        rows.append((f"2026-07-{day:02d}T00:00:00Z", cost))

    con = duckdb.connect()
    con.execute(
        'CREATE TABLE t("bill_billing_period_start_date" VARCHAR, '
        '"line_item_line_item_type" VARCHAR, "line_item_product_code" VARCHAR, '
        '"line_item_usage_type" VARCHAR, "line_item_resource_id" VARCHAR, '
        '"line_item_usage_amount" DOUBLE, "line_item_unblended_cost" DOUBLE, '
        '"line_item_usage_start_date" VARCHAR)'
    )
    con.executemany(
        "INSERT INTO t VALUES ('2026-07-01T00:00:00Z','Usage','AmazonEC2',"
        "'BoxUsage:m5.large','i-0abc',1.0,?,?)",
        [(cost, stamp) for stamp, cost in rows],
    )
    con.execute(f"COPY (SELECT * FROM t) TO '{path}' (FORMAT PARQUET)")
    con.close()

    with Store() as store:
        cur.ingest(store, str(path))
        found = trends.spikes(store, min_delta=50.0)

    assert len(found) == 1
    assert found[0].day == "2026-07-20"
    assert found[0].amount > found[0].baseline * 10
    assert "against a" in found[0].describe()


def test_small_wobbles_are_not_spikes(tmp_path):
    """Statistics alone would flag a $3 wobble and bury the reader."""
    path = tmp_path / "wobble.parquet"
    con = duckdb.connect()
    con.execute(
        'CREATE TABLE t("bill_billing_period_start_date" VARCHAR, '
        '"line_item_line_item_type" VARCHAR, "line_item_product_code" VARCHAR, '
        '"line_item_usage_type" VARCHAR, "line_item_resource_id" VARCHAR, '
        '"line_item_usage_amount" DOUBLE, "line_item_unblended_cost" DOUBLE, '
        '"line_item_usage_start_date" VARCHAR)'
    )
    con.executemany(
        "INSERT INTO t VALUES ('2026-07-01T00:00:00Z','Usage','AmazonEC2',"
        "'BoxUsage:t3.nano','i-0tiny',1.0,?,?)",
        [(3.0 if d == 20 else 0.10, f"2026-07-{d:02d}T00:00:00Z") for d in range(1, 21)],
    )
    con.execute(f"COPY (SELECT * FROM t) TO '{path}' (FORMAT PARQUET)")
    con.close()

    with Store() as store:
        cur.ingest(store, str(path))
        assert trends.spikes(store) == []  # statistically extreme, financially trivial


# --- fixing a schedulable finding -------------------------------------


def test_stoppable_resource_gets_a_schedule_tag_patch(tmp_path):
    """The window derived from the bill becomes the tag value."""
    from cloudlens.fixtures import repo as repo_fixture
    from cloudlens.fix import patch as fixer
    from cloudlens.model import inventory, provenance

    cur_path, _ = synth.generate(tmp_path / "cur")
    repo_path = repo_fixture.generate(tmp_path / "repo")

    with Store() as store:
        ingested = cur.ingest(store, str(cur_path))
        coverage = provenance.attribute(
            inventory.build(store, ingested.schema), repo_root=repo_path
        )
        findings = shape.schedulable(
            store, attributions=coverage.attributions, months=2
        )

    worker = next(f for f in findings if f.resource_id == "i-0uatworker")
    assert worker.detail["schedule"] == "mon-fri:0900-1800-utc"

    built = fixer.build(worker, worker.detail.get("_patch"), repo_root=repo_path)
    assert built.kind == "diff"
    assert '+    Schedule = "mon-fri:0900-1800-utc"' in built.diff
    assert 'Name = "uat-worker"' in built.diff  # the existing tag survives


def test_rds_restart_caveat_is_stated(store):
    """A stopped RDS instance restarts itself after seven days."""
    worker = next(
        f for f in shape.schedulable(store, months=2)
        if f.detail.get("stoppable")
    )
    assert "restarts itself after seven days" in worker.failure_statement


def test_unstoppable_resource_is_not_told_to_schedule(store):
    """A NAT gateway has no stopped state: 'schedule it off' is impossible,
    not merely a smaller version of the fix."""
    nat = next(
        f for f in shape.schedulable(store, months=2)
        if f.resource_id == "nat-0shaped1"
    )

    assert nat.detail["stoppable"] is False
    assert "cannot be scheduled" in nat.title
    assert "cannot be stopped and started" in nat.fix
    assert "_patch" not in nat.detail


def test_tag_merges_into_an_existing_block():
    from cloudlens.fix import hcl

    source = (
        'resource "aws_instance" "x" {\n'
        '  instance_type = "t3.large"\n\n'
        "  tags = {\n"
        '    Name = "keep-me"\n'
        "  }\n"
        "}\n"
    )
    edited, _ = hcl.set_tag(source, 1, "Schedule", "mon-fri:0900-1800-utc")

    assert 'Name = "keep-me"' in edited
    assert 'Schedule = "mon-fri:0900-1800-utc"' in edited
    assert edited.count("tags = {") == 1  # merged, not duplicated


def test_tag_block_is_created_when_absent():
    from cloudlens.fix import hcl

    source = 'resource "aws_instance" "x" {\n  instance_type = "t3.large"\n}\n'
    edited, _ = hcl.set_tag(source, 1, "Schedule", "mon-fri:0900-1800-utc")

    assert "tags = {" in edited
    assert edited.rstrip().endswith("}")
    assert 'instance_type = "t3.large"' in edited


def test_tag_already_correct_produces_no_diff():
    """A correct resource must not generate review noise."""
    from cloudlens.fix import hcl

    source = (
        'resource "aws_instance" "x" {\n'
        "  tags = {\n"
        '    Schedule = "mon-fri:0900-1800-utc"\n'
        "  }\n"
        "}\n"
    )
    assert hcl.set_tag(source, 1, "Schedule", "mon-fri:0900-1800-utc") is None


# --- incomplete periods (found by real data) --------------------------


def _period_store(tmp_path, rows, name="periods.parquet"):
    """rows: (usage_start, cost)."""
    path = tmp_path / name
    con = duckdb.connect()
    con.execute(
        'CREATE TABLE t("bill_billing_period_start_date" VARCHAR, '
        '"line_item_line_item_type" VARCHAR, "line_item_product_code" VARCHAR, '
        '"line_item_usage_type" VARCHAR, "line_item_resource_id" VARCHAR, '
        '"line_item_usage_amount" DOUBLE, "line_item_unblended_cost" DOUBLE, '
        '"line_item_usage_start_date" VARCHAR)'
    )
    con.executemany(
        "INSERT INTO t VALUES (?,'Usage','AmazonEC2','BoxUsage:m5.large','i-0abc',1.0,?,?)",
        [(f"{stamp[:7]}-01T00:00:00Z", cost, stamp) for stamp, cost in rows],
    )
    con.execute(f"COPY (SELECT * FROM t) TO '{path}' (FORMAT PARQUET)")
    con.close()

    store = Store()
    cur.ingest(store, str(path))
    return store


def test_incomplete_period_is_detected(tmp_path):
    """A month whose data stops early is not comparable to a full one."""
    rows = [(f"2026-06-{d:02d}T00:00:00Z", 10.0) for d in range(1, 31)]      # full
    rows += [(f"2026-07-{d:02d}T00:00:00Z", 10.0) for d in range(1, 6)]      # 5 of 31
    store = _period_store(tmp_path, rows)

    summary = {p: complete for p, _, complete in trends.period_summary(store)}
    assert summary["2026-06"] is True
    assert summary["2026-07"] is False
    store.close()


def test_movers_ignore_the_partial_month(tmp_path):
    """Real data caught this: a 6-day August against a full July showed every
    service down ~85%, which is the calendar rather than the bill."""
    rows = [(f"2026-05-{d:02d}T00:00:00Z", 10.0) for d in range(1, 32)]
    rows += [(f"2026-06-{d:02d}T00:00:00Z", 11.0) for d in range(1, 31)]
    rows += [(f"2026-07-{d:02d}T00:00:00Z", 10.0) for d in range(1, 4)]  # partial
    store = _period_store(tmp_path, rows)

    found = trends.movers(store, min_delta=0.01)
    assert found, "expected a comparison between the two complete months"
    # May ($310) -> June ($330) is a rise. Including partial July would have
    # produced a spurious ~90% collapse instead.
    assert found[0].delta > 0
    store.close()


def test_a_single_complete_period_yields_no_movers(tmp_path):
    rows = [(f"2026-06-{d:02d}T00:00:00Z", 10.0) for d in range(1, 31)]
    rows += [(f"2026-07-{d:02d}T00:00:00Z", 10.0) for d in range(1, 4)]
    store = _period_store(tmp_path, rows)

    assert trends.movers(store) == []
    store.close()
