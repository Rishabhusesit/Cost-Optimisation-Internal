"""Tests for the report model and its spreadsheet rendering."""

from __future__ import annotations

import pytest
from openpyxl import load_workbook

from cloudlens.fixtures import repo as repo_fixture
from cloudlens.fixtures import synth
from cloudlens.ingest import cur
from cloudlens.model import inventory, provenance, ratecard, reconcile
from cloudlens.report import model as report_model
from cloudlens.report import xlsx
from cloudlens.store import Store

EXPECTED_SHEETS = [
    "Summary",
    "Data quality",
    "Reconciliation",
    "Findings",
    "Attribution",
    "Open questions",
    "Rate card",
]


def _build(store, cur_path, *, repo=None, invoices=None):
    ingested = cur.ingest(store, str(cur_path))
    resources = inventory.build(store, ingested.schema)
    coverage = provenance.attribute(
        resources,
        repo_root=repo,
        unallocated_pool=inventory.unattributed_spend(store),
    )
    return report_model.build(
        cur_source=str(cur_path),
        cur_dialect=ingested.schema.dialect.value,
        line_items=ingested.row_count,
        billing_periods=ingested.billing_periods,
        reconciliation=reconcile.reconcile(store, expected_totals=invoices),
        rate_card=ratecard.derive(store),
        coverage=coverage,
        effective_discount=ratecard.effective_discount(store),
        repo_root=str(repo) if repo else None,
    )


@pytest.fixture(scope="session")
def estate(tmp_path_factory):
    root = tmp_path_factory.mktemp("report-estate")
    cur_path, truth = synth.generate(root / "cur")
    repo_path = repo_fixture.generate(root / "repo")
    return cur_path, repo_path, truth


@pytest.fixture
def clean_report(estate):
    """Everything available: reconciled, discounted, code read."""
    cur_path, repo_path, truth = estate
    with Store() as store:
        yield _build(store, cur_path, repo=repo_path, invoices=truth.invoice_totals)


# --- the report model -------------------------------------------------


def test_clean_run_has_no_caveats(clean_report):
    assert clean_report.caveats == []
    assert clean_report.figures_are_trustworthy


def test_unreconciled_run_is_flagged_as_a_warning(estate):
    """No invoice supplied means nothing has been verified — say so."""
    cur_path, repo_path, _ = estate
    with Store() as store:
        built = _build(store, cur_path, repo=repo_path, invoices=None)

    severities = {c.severity for c in built.caveats}
    assert "warning" in severities
    assert not built.figures_are_trustworthy
    assert any("reconciled" in c.message.lower() for c in built.caveats)


def test_failed_reconciliation_is_blocking(estate):
    cur_path, repo_path, truth = estate
    wrong = {p: v * 1.5 for p, v in truth.invoice_totals.items()}
    with Store() as store:
        built = _build(store, cur_path, repo=repo_path, invoices=wrong)

    assert any(c.severity == "blocking" for c in built.caveats)
    assert not built.figures_are_trustworthy


def test_missing_repo_is_called_out(estate):
    cur_path, _, truth = estate
    with Store() as store:
        built = _build(store, cur_path, repo=None, invoices=truth.invoice_totals)

    assert any("source code" in c.message.lower() or "tags" in c.message.lower()
               for c in built.caveats)


def test_data_quality_states_what_was_unavailable(clean_report):
    checks = {row[0] for row in clean_report.data_quality_rows()}
    assert "Reconciled to invoice" in checks
    assert "Negotiated rates visible" in checks
    assert "Source code available" in checks
    assert "Line items with a resource id" in checks


def test_coverage_rows_include_the_residual(clean_report):
    """The honest rows must be present, not just the attributed ones."""
    labels = [row[1] for row in clean_report.coverage_rows()]
    assert "no owner found" in labels
    assert "no resource id on the line item" in labels


def test_coverage_shares_sum_to_one(clean_report):
    shares = [row[3] for row in clean_report.coverage_rows()]
    assert sum(shares) == pytest.approx(1.0, abs=1e-9)


# --- the spreadsheet --------------------------------------------------


def test_workbook_has_every_sheet(clean_report, tmp_path):
    path = xlsx.write(clean_report, tmp_path / "report.xlsx")
    book = load_workbook(path)
    assert book.sheetnames == EXPECTED_SHEETS


def test_data_quality_is_the_second_sheet(clean_report, tmp_path):
    """Placed before findings on purpose — it qualifies everything after it."""
    path = xlsx.write(clean_report, tmp_path / "report.xlsx")
    assert load_workbook(path).sheetnames[1] == "Data quality"


def test_attribution_sheet_carries_the_evidence(clean_report, tmp_path):
    path = xlsx.write(clean_report, tmp_path / "report.xlsx")
    sheet = load_workbook(path)["Attribution"]

    headers = [c.value for c in sheet[1]]
    assert "Evidence" in headers and "Rung" in headers and "Code path" in headers

    rows = list(sheet.iter_rows(min_row=2, values_only=True))
    assert len(rows) == 9
    by_resource = {row[0]: row for row in rows}

    ec2 = by_resource["i-0aaa1111"]
    assert ec2[headers.index("Rung")] == 1
    assert ec2[headers.index("Code path")] == "infra/orders/main.tf"
    assert "terraform state" in ec2[headers.index("Evidence")]


def test_unattributed_resource_reaches_open_questions(clean_report, tmp_path):
    path = xlsx.write(clean_report, tmp_path / "report.xlsx")
    rows = list(
        load_workbook(path)["Open questions"].iter_rows(min_row=2, values_only=True)
    )
    assert {row[0] for row in rows} == {
        "arn:aws:s3:::example-bucket",
        "eipalloc-0idle01",
    }
    assert all("Which team owns this" in row[2] for row in rows)


def test_money_columns_are_numeric_not_text(clean_report, tmp_path):
    """Finance will sum these; strings would silently break the totals."""
    path = xlsx.write(clean_report, tmp_path / "report.xlsx")
    sheet = load_workbook(path)["Attribution"]

    cost = sheet.cell(row=2, column=4)
    assert isinstance(cost.value, (int, float))
    assert cost.number_format == "#,##0.00"


def test_headers_are_frozen_for_scrolling(clean_report, tmp_path):
    path = xlsx.write(clean_report, tmp_path / "report.xlsx")
    book = load_workbook(path)
    for name in EXPECTED_SHEETS:
        assert book[name].freeze_panes == "A2"


def test_caveats_appear_in_the_workbook(estate, tmp_path):
    cur_path, repo_path, _ = estate
    with Store() as store:
        built = _build(store, cur_path, repo=repo_path, invoices=None)
    path = xlsx.write(built, tmp_path / "report.xlsx")

    text = " ".join(
        str(cell.value)
        for row in load_workbook(path)["Summary"].iter_rows(values_only=False)
        for cell in row
        if cell.value
    )
    assert "Caveats" in text
    assert "warning" in text


def test_empty_open_questions_still_produces_a_sheet(tmp_path):
    """A fully attributed estate must not silently lose the sheet."""
    cur_path, truth = synth.generate(tmp_path / "cur")
    with Store() as store:
        ingested = cur.ingest(store, str(cur_path))
        built = report_model.build(
            cur_source=str(cur_path),
            cur_dialect=ingested.schema.dialect.value,
            line_items=ingested.row_count,
            billing_periods=ingested.billing_periods,
            reconciliation=reconcile.reconcile(
                store, expected_totals=truth.invoice_totals
            ),
            rate_card=ratecard.derive(store),
            coverage=provenance.Coverage(attributions=[], unallocated_pool=0.0),
            effective_discount=ratecard.effective_discount(store),
            repo_root=None,
        )
    path = xlsx.write(built, tmp_path / "empty.xlsx")
    assert "Open questions" in load_workbook(path).sheetnames


def test_every_verdict_renders(tmp_path):
    """Adding a Verdict member broke the report with a KeyError, because three
    places map the enum exhaustively and only one was updated. Any new member
    must render everywhere rather than crashing the deliverable."""
    from cloudlens.model.reconcile import PeriodResult, Reconciliation, Verdict

    for verdict in Verdict:
        period = PeriodResult(
            billing_period="2026-08",
            computed=100.0,
            expected=None if verdict is Verdict.NO_REFERENCE else 100.0,
            complete=verdict is not Verdict.IN_PROGRESS,
        )
        if verdict is Verdict.FAIL:
            period = PeriodResult("2026-08", 100.0, 50.0, {}, True)

        built = report_model.build(
            cur_source="x", cur_dialect="v2", line_items=1,
            billing_periods=["2026-08"],
            reconciliation=Reconciliation(periods=[period], tolerance=0.005),
            rate_card=ratecard.RateCard(rates=[], billing_periods=["2026-08"]),
            coverage=provenance.Coverage(attributions=[], unallocated_pool=0.0),
            effective_discount=None, repo_root=None,
        )
        rows = built.data_quality_rows()
        assert rows[0][1], f"{verdict} rendered no status"
        xlsx.write(built, tmp_path / f"{verdict.value}.xlsx")
