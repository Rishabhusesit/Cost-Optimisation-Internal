"""XLSX export.

A practitioner asked for exactly this: a chatbot that answers stakeholders'
financial questions "with a damn Excel". The spreadsheet is the artifact that
travels to finance, so it is a first-class output rather than an afterthought.

DuckDB's excel extension can only write a single sheet per file — APPEND adds
rows, not sheets — so this uses openpyxl, which also gives the formatting a
finance-facing document needs.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from cloudlens.report.model import Report
from cloudlens.model.reconcile import Verdict

HEADER_FILL = PatternFill("solid", fgColor="0B4F6C")
HEADER_FONT = Font(bold=True, color="FFFFFF")
BAD_FILL = PatternFill("solid", fgColor="F8D7DA")
WARN_FILL = PatternFill("solid", fgColor="FFF3CD")
GOOD_FILL = PatternFill("solid", fgColor="D4EDDA")

MONEY = '#,##0.00'
RATE = '#,##0.00000000'
PERCENT = '0.0%'


@dataclass(frozen=True)
class Column:
    header: str
    width: int = 18
    number_format: str | None = None


def write(report: Report, path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    book = Workbook()
    book.remove(book.active)  # drop the default sheet

    _summary(book, report)
    _data_quality(book, report)
    _reconciliation(book, report)
    _findings(book, report)
    _attribution(book, report)
    _open_questions(book, report)
    _rate_card(book, report)

    book.save(path)
    return path


def _sheet(book: Workbook, title: str, columns: list[Column]) -> Worksheet:
    sheet = book.create_sheet(title)
    sheet.append([c.header for c in columns])

    for index, column in enumerate(columns, start=1):
        cell = sheet.cell(row=1, column=index)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        sheet.column_dimensions[get_column_letter(index)].width = column.width

    sheet.freeze_panes = "A2"
    return sheet


def _add(sheet: Worksheet, columns: list[Column], values: list) -> int:
    sheet.append(values)
    row = sheet.max_row
    for index, column in enumerate(columns, start=1):
        if column.number_format:
            sheet.cell(row=row, column=index).number_format = column.number_format
    return row


def _summary(book: Workbook, report: Report) -> None:
    columns = [Column("Measure", 34), Column("Value", 52)]
    sheet = _sheet(book, "Summary", columns)

    rows = [
        ("Generated (UTC)", report.generated_at.strftime("%Y-%m-%d %H:%M")),
        ("CUR source", report.cur_source),
        ("CUR dialect", report.cur_dialect),
        ("Line items", f"{report.line_items:,}"),
        ("Billing periods", ", ".join(report.billing_periods)),
        ("Total net amortized spend", f"{report.total_cost:,.2f}"),
        ("Reconciled to invoice", "yes" if report.figures_are_trustworthy else "NO"),
        (
            "Discount off public pricing",
            f"{report.effective_discount * 100:.1f}%"
            if report.effective_discount
            else "none visible",
        ),
        ("Findings", str(len(report.findings))),
        (
            "Expected monthly saving",
            f"{report.expected_monthly_saving:,.2f}",
        ),
        (
            "Saving range (worst / best)",
            f"{report.saving_bounds[0]:,.2f} - {report.saving_bounds[1]:,.2f}",
        ),
        (
            "Proved against the real bill",
            f"{report.proved_monthly_saving:,.2f} "
            f"({report.proved_count} of {len(report.findings)} findings replayed)",
        ),
        ("Spend with an owner", f"{report.attributed_fraction * 100:.1f}%"),
        ("Spend without an owner", f"{report.unattributed_cost:,.2f}"),
        (
            "Unallocated pool (no resource id)",
            f"{report.coverage.unallocated_pool:,.2f}",
        ),
    ]
    for measure, value in rows:
        row = _add(sheet, columns, [measure, value])
        if measure == "Reconciled to invoice":
            sheet.cell(row=row, column=2).fill = (
                GOOD_FILL if report.figures_are_trustworthy else BAD_FILL
            )

    if report.caveats:
        sheet.append([])
        heading = sheet.cell(row=sheet.max_row + 1, column=1, value="Caveats")
        heading.font = Font(bold=True)
        for caveat in report.caveats:
            row = _add(sheet, columns, [caveat.severity, caveat.message])
            sheet.cell(row=row, column=1).fill = {
                "blocking": BAD_FILL,
                "warning": WARN_FILL,
                "note": WARN_FILL,
            }[caveat.severity]
            sheet.cell(row=row, column=2).alignment = Alignment(wrap_text=True)


def _data_quality(book: Workbook, report: Report) -> None:
    """Second sheet on purpose — what we could not see, before what we found."""
    columns = [Column("Check", 30), Column("Status", 20), Column("What this means", 84)]
    sheet = _sheet(book, "Data quality", columns)

    for check, status, meaning in report.data_quality_rows():
        row = _add(sheet, columns, [check, status, meaning])
        sheet.cell(row=row, column=3).alignment = Alignment(wrap_text=True)
        lowered = status.lower()
        if lowered.startswith("no") and "invoice" not in lowered:
            sheet.cell(row=row, column=2).fill = WARN_FILL
        elif "no —" in lowered or lowered == "no":
            sheet.cell(row=row, column=2).fill = BAD_FILL
        elif lowered == "yes":
            sheet.cell(row=row, column=2).fill = GOOD_FILL


def _reconciliation(book: Workbook, report: Report) -> None:
    columns = [
        Column("Billing period", 16),
        Column("Computed", 16, MONEY),
        Column("Invoice", 16, MONEY),
        Column("Delta", 14, MONEY),
        Column("Delta %", 12, PERCENT),
        Column("Verdict", 20),
    ]
    sheet = _sheet(book, "Reconciliation", columns)

    for period in report.reconciliation.periods:
        verdict = period.verdict(report.reconciliation.tolerance)
        row = _add(
            sheet,
            columns,
            [
                period.billing_period,
                period.computed,
                period.expected,
                period.delta,
                period.delta_fraction,
                verdict.value,
            ],
        )
        sheet.cell(row=row, column=6).fill = {
            Verdict.PASS: GOOD_FILL,
            Verdict.FAIL: BAD_FILL,
            Verdict.NO_REFERENCE: WARN_FILL,
            Verdict.IN_PROGRESS: WARN_FILL,
        }[verdict]


def _findings(book: Workbook, report: Report) -> None:
    columns = [
        Column("ID", 22),
        Column("Finding", 46),
        Column("Class", 15),
        Column("Monthly saving", 16, MONEY),
        Column("Annual", 14, MONEY),
        Column("Confidence", 13),
        Column("Risk", 10),
        Column("Resource", 32),
        Column("Owner / team", 24),
        Column("Where", 30),
        Column("Best practice", 26),
        Column("Fix", 60),
        Column("Blast radius", 60),
        Column("Rollback", 50),
        Column("If we are wrong", 60),
        Column("Evidence", 90),
        Column("Replayed against the real bill", 90),
    ]
    sheet = _sheet(book, "Findings", columns)

    for finding in report.findings:
        row = _add(
            sheet,
            columns,
            [
                finding.id,
                finding.title,
                finding.waste_class.value,
                finding.monthly_saving,
                finding.annual_saving,
                finding.confidence.value,
                finding.risk.value,
                finding.resource_id,
                finding.team or finding.owner,
                finding.location,
                finding.citation,
                finding.fix,
                finding.blast_radius,
                finding.rollback,
                finding.failure_statement,
                " | ".join(finding.evidence),
                _replay_text(report, finding),
            ],
        )
        for column_index in (12, 13, 14, 15, 16, 17):
            sheet.cell(row=row, column=column_index).alignment = Alignment(wrap_text=True)
        if finding.confidence.value == "bounded":
            sheet.cell(row=row, column=6).fill = WARN_FILL
        if finding.risk.value in ("medium", "high"):
            sheet.cell(row=row, column=7).fill = WARN_FILL


def _replay_text(report: Report, finding) -> str:
    replay = report.backtests.get(finding.id)
    if replay is None:
        return ""
    if not replay.ran:
        return replay.unavailable or ""
    return " ".join([replay.narrative(), *replay.caveats])


def _attribution(book: Workbook, report: Report) -> None:
    columns = [
        Column("Resource", 40),
        Column("Service", 16),
        Column("Region", 14),
        Column("Net amortized cost", 20, MONEY),
        Column("Rung", 8),
        Column("Source", 26),
        Column("Team", 22),
        Column("Owner", 20),
        Column("Code path", 30),
        Column("Line", 8),
        Column("Terraform address", 34),
        Column("First billed", 14),
        Column("Evidence", 80),
    ]
    sheet = _sheet(book, "Attribution", columns)

    ordered = sorted(report.coverage.attributions, key=lambda a: a.cost, reverse=True)
    for attribution in ordered:
        resource = attribution.resource
        row = _add(
            sheet,
            columns,
            [
                resource.resource_id,
                resource.product_code,
                resource.region,
                attribution.cost,
                int(attribution.rung) if attribution.rung else None,
                attribution.rung.label if attribution.rung else "no owner found",
                attribution.team,
                attribution.owner,
                attribution.code_path,
                attribution.code_line,
                attribution.terraform_address,
                resource.first_seen.strftime("%Y-%m-%d") if resource.first_seen else None,
                " | ".join(attribution.evidence),
            ],
        )
        if attribution.rung is None:
            sheet.cell(row=row, column=6).fill = WARN_FILL


def _open_questions(book: Workbook, report: Report) -> None:
    columns = [
        Column("Resource", 40),
        Column("Cost", 14, MONEY),
        Column("Question for a human", 110),
    ]
    sheet = _sheet(book, "Open questions", columns)

    for attribution, question in zip(
        report.coverage.unattributed, report.open_questions()
    ):
        row = _add(
            sheet, columns, [attribution.resource.resource_id, attribution.cost, question]
        )
        sheet.cell(row=row, column=3).alignment = Alignment(wrap_text=True)


def _rate_card(book: Workbook, report: Report) -> None:
    columns = [
        Column("Service", 18),
        Column("Usage type", 34),
        Column("Region", 14),
        Column("Instance type", 18),
        Column("Effective rate", 20, RATE),
        Column("Usage", 16, MONEY),
        Column("Net amortized cost", 20, MONEY),
        Column("Line items", 12),
        Column("Confidence", 14),
    ]
    sheet = _sheet(book, "Rate card", columns)

    for rate in report.rate_card.rates:
        row = _add(
            sheet,
            columns,
            [
                rate.product_code,
                rate.usage_type,
                rate.region,
                rate.instance_type,
                rate.effective_rate,
                rate.usage_amount,
                rate.net_amortized_cost,
                rate.line_items,
                rate.confidence.value,
            ],
        )
        if rate.confidence.value == "sparse":
            sheet.cell(row=row, column=9).fill = WARN_FILL
