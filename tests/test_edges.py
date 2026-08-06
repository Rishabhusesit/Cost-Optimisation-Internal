"""Tests for flow log ingest and edge costing."""

from __future__ import annotations

import gzip

import pytest

from cloudlens.analyze import edges
from cloudlens.analyze.findings import Confidence, Risk, WasteClass
from cloudlens.fixtures import flows, synth
from cloudlens.ingest import cur, flowlogs
from cloudlens.store import Store


@pytest.fixture(scope="session")
def sources(tmp_path_factory):
    root = tmp_path_factory.mktemp("edges")
    cur_path, _ = synth.generate(root / "cur")
    return (
        cur_path,
        flows.generate_text(root / "flow" / "logs.gz"),
        flows.generate_parquet(root / "flow" / "logs.parquet"),
    )


@pytest.fixture(params=["text", "parquet"])
def loaded(request, sources):
    """Both delivery formats must behave identically."""
    cur_path, text_path, parquet_path = sources
    flow_path = text_path if request.param == "text" else parquet_path

    with Store() as store:
        cur.ingest(store, str(cur_path))
        yield store, flowlogs.ingest(store, flow_path)


# --- ingest -----------------------------------------------------------


def test_both_formats_load_identically(loaded):
    store, logs = loaded
    assert logs.row_count == 6
    assert logs.supports_service_edges
    assert logs.supports_cross_az
    assert logs.missing_fields == []


def test_field_names_are_normalised(loaded):
    """Parquet uses underscores, text uses hyphens; SQL is written one way."""
    _, logs = loaded
    assert "pkt-dst-aws-service" in logs.fields
    assert "flow-direction" in logs.fields
    assert not any("_" in field for field in logs.fields)


def test_default_format_is_detected_as_insufficient(tmp_path):
    """Flow logs can be enabled and still lack what edge costing needs."""
    path = tmp_path / "default.gz"
    with gzip.open(path, "wt") as handle:
        handle.write(" ".join(flowlogs.DEFAULT_FIELDS) + "\n")
        handle.write(
            "5 444455556666 eni-0abc 10.0.0.1 10.0.0.2 1 2 6 10 1000 "
            "1780000000 1780003600 ACCEPT OK\n"
        )

    with Store() as store:
        logs = flowlogs.ingest(store, path)

    assert not logs.supports_service_edges
    assert flowlogs.REQUIRED_FOR_SERVICE_EDGES in logs.missing_fields


def test_text_header_can_be_read_without_loading(sources):
    _, text_path, _ = sources
    header = flowlogs.read_text_header(text_path)
    assert "pkt-dst-aws-service" in header


def test_sampling_reduces_rows_deterministically(sources):
    cur_path, text_path, _ = sources
    with Store() as store:
        cur.ingest(store, str(cur_path))
        first = flowlogs.ingest(store, text_path, sample_fraction=0.5)
        count_a = store.scalar(f"SELECT COUNT(*) FROM {flowlogs.TABLE}")
        flowlogs.ingest(store, text_path, sample_fraction=0.5)
        count_b = store.scalar(f"SELECT COUNT(*) FROM {flowlogs.TABLE}")

    assert first.sampled
    assert count_a == count_b  # repeated runs must agree


# --- the rate comes from the bill, not a price list -------------------


def test_nat_rate_is_derived_from_the_customers_own_bill(loaded):
    store, _ = loaded
    rate = edges.nat_processing_rate(store)
    # Derived from every NatGateway-Bytes line in the bill, net of the 16%
    # enterprise discount — not from a published price list.
    assert rate is not None
    assert rate == pytest.approx(0.045 * (1 - synth.EDP_DISCOUNT), rel=0.01)


def test_nat_gateways_are_found_from_the_cur(loaded):
    store, _ = loaded
    # Both NAT gateways in the fixture are billed, so both are candidates.
    assert set(edges.nat_gateway_ids(store)) == {"nat-0idle99", "nat-0shaped1"}


# --- the flagship finding ---------------------------------------------


def test_s3_over_nat_is_found_and_priced(loaded):
    store, logs = loaded
    findings = edges.analyze(store, logs, months=2)

    s3 = next(f for f in findings if f.detail["service"] == "S3")
    rate = edges.nat_processing_rate(store)

    assert s3.detail["gigabytes"] == pytest.approx(flows.PLANTED_S3_GB, rel=1e-6)
    assert s3.monthly_saving == pytest.approx(flows.PLANTED_S3_GB * rate / 2, rel=1e-6)
    assert s3.waste_class is WasteClass.ARCHITECTURE
    assert s3.confidence is Confidence.MEASURED


def test_the_fix_carries_no_risk(loaded):
    """A gateway endpoint is free and the change is a route table entry."""
    store, logs = loaded
    s3 = next(f for f in edges.analyze(store, logs, months=2)
              if f.detail["service"] == "S3")

    assert s3.risk is Risk.NONE
    assert "costs nothing" in " ".join(s3.evidence)
    assert "route table" in s3.blast_radius.lower()
    assert s3.rollback


def test_rejected_traffic_is_not_counted(loaded):
    """Blocked flows cost nothing, so counting them invents a saving."""
    store, logs = loaded
    s3 = next(f for f in edges.analyze(store, logs, months=2)
              if f.detail["service"] == "S3")
    assert s3.detail["gigabytes"] < flows.PLANTED_S3_GB + flows.DECOY_GB


def test_services_without_a_gateway_endpoint_are_not_flagged(loaded):
    """Kinesis has no free gateway endpoint, so there is nothing to claim."""
    store, logs = loaded
    services = {f.detail["service"] for f in edges.analyze(store, logs, months=2)}
    assert "KINESIS" not in services


def test_traffic_not_traversing_nat_is_not_flagged(loaded):
    """4 TB reaches S3 from an app ENI directly — it pays no NAT toll."""
    store, logs = loaded
    findings = edges.analyze(store, logs, months=2)
    assert all(f.resource_id == "nat-0idle99" for f in findings)


def test_savings_are_monthly(loaded):
    store, logs = loaded
    one = edges.analyze(store, logs, months=1)[0]
    two = edges.analyze(store, logs, months=2)[0]
    assert one.monthly_saving == pytest.approx(two.monthly_saving * 2)


# --- degradation ------------------------------------------------------


def test_missing_service_field_yields_nothing_rather_than_a_guess(tmp_path):
    path = tmp_path / "default.gz"
    with gzip.open(path, "wt") as handle:
        handle.write(" ".join(flowlogs.DEFAULT_FIELDS) + "\n")
        handle.write(
            "5 444455556666 nat-0idle99 10.0.0.1 52.216.0.1 1 443 6 10 "
            "999999999 1780000000 1780003600 ACCEPT OK\n"
        )

    cur_path, _ = synth.generate(tmp_path / "cur")
    with Store() as store:
        cur.ingest(store, str(cur_path))
        logs = flowlogs.ingest(store, path)
        assert edges.analyze(store, logs, months=1) == []


def test_no_nat_rate_means_no_finding(tmp_path, sources):
    """Without NAT bytes in the bill there is no rate to price against."""
    import duckdb

    _, text_path, _ = sources
    path = tmp_path / "no-nat.parquet"
    con = duckdb.connect()
    con.execute(
        f"""
        COPY (SELECT
            '2026-07-01T00:00:00Z' AS "bill_billing_period_start_date",
            'Usage' AS "line_item_line_item_type",
            'AmazonEC2' AS "line_item_product_code",
            'BoxUsage:m5.large' AS "line_item_usage_type",
            'i-0abc' AS "line_item_resource_id",
            100.0 AS "line_item_usage_amount",
            10.0 AS "line_item_unblended_cost"
        ) TO '{path}' (FORMAT PARQUET)
        """
    )
    con.close()

    with Store() as store:
        cur.ingest(store, str(path))
        logs = flowlogs.ingest(store, text_path)
        assert edges.nat_processing_rate(store) is None
        assert edges.analyze(store, logs, months=1) == []


def test_top_edges_lists_the_busiest_paths(loaded):
    store, logs = loaded
    top = edges.top_edges(store, logs)

    assert top
    assert top == sorted(top, key=lambda e: e.gigabytes, reverse=True)
    assert any(edge.destination == "S3" for edge in top)
