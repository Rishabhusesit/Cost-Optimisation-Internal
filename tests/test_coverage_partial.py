"""Coverage on a billing export that only holds the month still running.

Partial periods are excluded from rates because a half-finished month is not
comparable to a whole one. But a freshly created export contains nothing else,
so excluding it excluded everything: coverage reported "$1.00/month examined
across 0 cost driver(s)" — a fabricated dollar over an empty set, on the first
run a new user ever does.
"""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from cloudlens.cli import app
from cloudlens.store import Store

runner = CliRunner()


@pytest.fixture
def partial_month(monkeypatch):
    """One period, still in progress — what day one actually looks like."""
    def fake_ingest(store, *a, **k):
        store.sql("""
            CREATE TABLE cur_lines AS SELECT * FROM (VALUES
                ('AmazonVPC','USE1-PublicIPv4:InUseAddress','eni-1',
                 'us-east-1', 425.0, 2.50, '2026-08', DATE '2026-08-07'),
                ('AmazonEC2','EBS:VolumeUsage.gp2','vol-1',
                 'us-east-1', 4.7, 0.44, '2026-08', DATE '2026-08-07')
            ) AS t(product_code, usage_type, resource_id, region,
                   usage_amount, net_amortized_cost, billing_period, usage_start)
        """)
        return type("I", (), {"schema": None, "row_count": 2,
                              "billing_periods": ["2026-08"]})()

    monkeypatch.setattr("cloudlens.cli._ingest", fake_ingest)


def test_a_partial_month_is_still_examined(partial_month, monkeypatch):
    monkeypatch.setattr("cloudlens.cli._assemble",
                        lambda store, *a, **k: _assembled(store))
    result = runner.invoke(app, ["coverage", "--profile", "x"])

    assert "0 cost driver" not in result.output
    assert "$1.00" not in result.output, "fabricated a dollar over empty data"
    assert "partial month" in result.output.lower()


def _assembled(store):
    from cloudlens.cli import _ingest

    _ingest(store, None)
    return type("Built", (), {"findings": [], "caveats": []})()
