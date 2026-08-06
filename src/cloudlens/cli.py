"""cloudlens CLI.

Design constraint: the engine may be as complex as it needs to be, but what the
user does must be one line.
"""

from __future__ import annotations

import json
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from cloudlens.ingest import cur
from cloudlens.model import ratecard, reconcile
from cloudlens.store import Store

app = typer.Typer(
    add_completion=False,
    help="Cost findings priced at your real negotiated rates, reconciled to your invoice.",
)
console = Console()


def _money(x: float) -> str:
    return f"${x:,.2f}"


@app.command()
def scan(
    cur_path: str = typer.Option(
        ..., "--cur", help="CUR location: local path, glob, or s3://bucket/prefix"
    ),
    invoices: Path | None = typer.Option(
        None,
        "--invoices",
        help='JSON of actual invoice totals, e.g. {"2026-07": 12345.67}. '
        "Without it we cannot reconcile, and we will say so.",
    ),
    s3_region: str = typer.Option("us-east-1", "--s3-region"),
    tolerance: float = typer.Option(
        reconcile.DEFAULT_TOLERANCE, "--tolerance", help="Reconciliation tolerance"
    ),
    top: int = typer.Option(15, "--top", help="Rate card rows to display"),
):
    """Ingest a CUR, derive the real rate card, and reconcile to the invoice."""
    with Store() as store:
        with console.status("Reading CUR..."):
            ingested = cur.ingest(store, cur_path, s3_region=s3_region)

        console.print(
            f"\n[bold]CUR[/bold]  {ingested.row_count:,} line items · "
            f"{len(ingested.billing_periods)} period(s) · "
            f"dialect [cyan]{ingested.schema.dialect.value}[/cyan]"
        )
        if not ingested.schema.has_net_columns:
            console.print(
                "[yellow]No net_* columns present.[/yellow] No enterprise discount "
                "is visible, so derived rates equal public pricing."
            )

        expected = json.loads(invoices.read_text()) if invoices else None
        result = reconcile.reconcile(
            store, expected_totals=expected, tolerance=tolerance
        )
        _print_reconciliation(result)

        card = ratecard.derive(store)
        discount = ratecard.effective_discount(store)
        _print_rate_card(card, discount, result, top)


def _print_reconciliation(result: reconcile.Reconciliation) -> None:
    table = Table(title="Reconciliation", title_justify="left", header_style="bold")
    table.add_column("Period")
    table.add_column("Computed", justify="right")
    table.add_column("Invoice", justify="right")
    table.add_column("Delta", justify="right")
    table.add_column("")

    for p in result.periods:
        verdict = p.verdict(result.tolerance)
        mark = {
            reconcile.Verdict.PASS: "[green]ties out[/green]",
            reconcile.Verdict.FAIL: "[red]MISMATCH[/red]",
            reconcile.Verdict.NO_REFERENCE: "[dim]no invoice given[/dim]",
        }[verdict]
        delta = (
            f"{p.delta_fraction * 100:+.2f}%" if p.delta_fraction is not None else "—"
        )
        table.add_row(
            p.billing_period,
            _money(p.computed),
            _money(p.expected) if p.expected is not None else "—",
            delta,
            mark,
        )
    console.print()
    console.print(table)

    if result.verdict is reconcile.Verdict.FAIL:
        console.print(
            "\n[bold red]Reconciliation gate: FAILED.[/bold red] "
            "Publishing the discrepancy instead of savings figures.\n"
            "Charge-type breakdown for the first failing period:"
        )
        for charge_type, amount in list(
            result.failures[0].charge_type_breakdown.items()
        )[:12]:
            console.print(f"    {charge_type:<28} {_money(amount):>14}")
    elif result.verdict is reconcile.Verdict.NO_REFERENCE:
        console.print(
            "\n[yellow]Not reconciled.[/yellow] Pass --invoices to verify totals "
            "against the real bill. Until then, figures are unverified."
        )
    else:
        console.print("\n[bold green]Reconciliation gate: PASSED.[/bold green]")


def _print_rate_card(
    card: ratecard.RateCard,
    discount: float | None,
    result: reconcile.Reconciliation,
    top: int,
) -> None:
    console.print(
        f"\n[bold]Rate card[/bold]  {len(card):,} rates derived from your own "
        f"billing data ({len(card.measured):,} measured)"
    )
    if discount:
        console.print(
            f"[green]Observed discount off public pricing: "
            f"{discount * 100:.1f}%[/green] — pricing findings at list price "
            f"would overstate savings by roughly this much."
        )

    table = Table(header_style="bold")
    table.add_column("Service")
    table.add_column("Usage type")
    table.add_column("Region")
    table.add_column("Effective rate", justify="right")
    table.add_column("Spend", justify="right")
    table.add_column("Conf.")

    for rate in card.rates[:top]:
        table.add_row(
            rate.product_code or "—",
            (rate.usage_type or "—")[:34],
            rate.region or "—",
            f"${rate.effective_rate:,.6f}",
            _money(rate.net_amortized_cost),
            rate.confidence.value,
        )
    console.print(table)

    if not result.figures_are_trustworthy:
        console.print(
            "\n[yellow]These rates are unverified[/yellow] — the reconciliation "
            "gate did not pass. Treat every downstream figure as provisional."
        )


@app.command()
def attribute(
    cur_path: str = typer.Option(..., "--cur", help="CUR location"),
    repo: Path | None = typer.Option(
        None, "--repo", help="Repo root. Without it, only tag-based rungs apply."
    ),
    s3_region: str = typer.Option("us-east-1", "--s3-region"),
    ask: int = typer.Option(5, "--ask", help="Unattributed resources to list"),
):
    """Work out who owns what, and report coverage per provenance rung."""
    from cloudlens.model import inventory, provenance

    with Store() as store:
        with console.status("Reading CUR..."):
            ingested = cur.ingest(store, cur_path, s3_region=s3_region)
            resources = inventory.build(store, ingested.schema)
            coverage = provenance.attribute(
                resources,
                repo_root=repo,
                unallocated_pool=inventory.unattributed_spend(store),
            )

    if repo is None:
        console.print(
            "\n[yellow]No repo given.[/yellow] Code is the only ownership source "
            "that survives longer than CloudTrail's 90-day window — pass --repo "
            "for materially better coverage."
        )

    pct = coverage.attributed_fraction * 100
    colour = "green" if pct >= 80 else "yellow" if pct >= 50 else "red"
    console.print(
        f"\n[bold]Attribution[/bold]  [{colour}]{pct:.1f}%[/{colour}] of "
        f"{_money(coverage.total_cost)} traced to an owner"
    )

    table = Table(title="Coverage by provenance rung", title_justify="left",
                  header_style="bold")
    table.add_column("Rung", justify="right")
    table.add_column("Source")
    table.add_column("Spend", justify="right")
    table.add_column("Share", justify="right")

    for rung, cost in coverage.by_rung().items():
        table.add_row(
            str(int(rung)),
            rung.label,
            _money(cost),
            f"{cost / coverage.total_cost * 100:.1f}%",
        )

    unattributed_cost = sum(a.cost for a in coverage.unattributed)
    if unattributed_cost:
        table.add_row(
            "—", "[red]no owner found[/red]", _money(unattributed_cost),
            f"{unattributed_cost / coverage.total_cost * 100:.1f}%",
        )
    if coverage.unallocated_pool:
        table.add_row(
            "—",
            "[dim]no resource id on the line item[/dim]",
            _money(coverage.unallocated_pool),
            f"{coverage.unallocated_pool / coverage.total_cost * 100:.1f}%",
        )
    console.print()
    console.print(table)

    pending = coverage.unattributed[:ask]
    if pending:
        console.print(
            f"\n[bold]{len(coverage.unattributed)} resource(s) need a human.[/bold] "
            "Everything we could infer is already filled in:"
        )
        for attribution in pending:
            console.print(f"  • {provenance.question_for(attribution)}")


@app.command()
def ask(
    cur_path: str = typer.Option(..., "--cur", help="CUR location"),
    repo: Path = typer.Option(Path("."), "--repo", help="Repo root"),
    limit: int = typer.Option(10, "--limit"),
    s3_region: str = typer.Option("us-east-1", "--s3-region"),
):
    """List the resources still needing a human, worst offenders first."""
    from cloudlens.model import inventory, provenance
    from cloudlens.ownership import answers

    with Store() as store:
        ingested = cur.ingest(store, cur_path, s3_region=s3_region)
        coverage = provenance.attribute(
            inventory.build(store, ingested.schema),
            repo_root=repo,
            unallocated_pool=inventory.unattributed_spend(store),
        )

    pending = coverage.unattributed[:limit]
    if not pending:
        console.print("\n[green]Nothing to ask.[/green] Every resource has an owner.")
        return

    total = sum(a.cost for a in coverage.unattributed)
    console.print(
        f"\n[bold]{len(coverage.unattributed)} resource(s) without an owner[/bold] "
        f"— {_money(total)} of spend\n"
    )
    for attribution in pending:
        console.print(f"  • {provenance.question_for(attribution)}")
        console.print(
            f"    [dim]cloudlens answer --repo {repo} "
            f"--resource {attribution.resource.resource_id} --team TEAM[/dim]\n"
        )

    file = answers.load(repo)
    console.print(f"[dim]Answers are recorded in {file.path} and committed with your code.[/dim]")


@app.command()
def answer(
    resource: str = typer.Option(..., "--resource", help="Resource id or ARN"),
    team: str | None = typer.Option(None, "--team"),
    owner: str | None = typer.Option(None, "--owner"),
    environment: str | None = typer.Option(None, "--environment"),
    note: str | None = typer.Option(None, "--note"),
    by: str | None = typer.Option(None, "--by", help="Who answered"),
    rule: bool = typer.Option(
        False, "--rule", help="Treat --resource as a glob covering many resources"
    ),
    repo: Path = typer.Option(Path("."), "--repo", help="Repo root"),
):
    """Record who owns a resource. Written to the repo, not a database."""
    from cloudlens.ownership import answers

    if not any((team, owner, environment)):
        console.print("[red]Give at least one of --team, --owner or --environment.[/red]")
        raise typer.Exit(1)

    file = answers.load(repo)
    if rule:
        file.add_rule(
            answers.Rule(
                match=resource, team=team, owner=owner,
                environment=environment, note=note,
            )
        )
        what = f"rule [cyan]{resource}[/cyan]"
    else:
        file.record(
            resource, team=team, owner=owner, environment=environment,
            note=note, answered_by=by,
        )
        what = f"[cyan]{resource}[/cyan]"

    path = file.save()
    console.print(f"\nRecorded {what} → {path}")
    console.print("[dim]Commit this file: the answer outlives any dashboard.[/dim]")


@app.command()
def tagplan(
    cur_path: str = typer.Option(..., "--cur", help="CUR location"),
    repo: Path = typer.Option(Path("."), "--repo", help="Repo root"),
    out: Path | None = typer.Option(None, "--out", help="Write Markdown here"),
    s3_region: str = typer.Option("us-east-1", "--s3-region"),
):
    """Turn recorded answers into changes you can apply. Nothing is applied."""
    from cloudlens.model import inventory, provenance
    from cloudlens.ownership import answers, plan

    with Store() as store:
        ingested = cur.ingest(store, cur_path, s3_region=s3_region)
        ownership = answers.load(repo)
        coverage = provenance.attribute(
            inventory.build(store, ingested.schema),
            repo_root=repo,
            unallocated_pool=inventory.unattributed_spend(store),
            ownership=ownership,
        )

    changes = plan.build(coverage.attributions, ownership, repo_root=repo)
    rendered = plan.render(changes)

    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered)
        console.print(f"\nTagging plan written to {out} ({len(changes)} change(s))")
    else:
        console.print(rendered)


def _assemble(
    store: Store, cur_path: str, repo: Path | None, invoices: Path | None,
    s3_region: str, tolerance: float,
):
    """Run the full pipeline and return the report model."""
    from cloudlens.model import inventory, provenance
    from cloudlens.report import model as report_model

    ingested = cur.ingest(store, cur_path, s3_region=s3_region)
    resources = inventory.build(store, ingested.schema)
    coverage = provenance.attribute(
        resources,
        repo_root=repo,
        unallocated_pool=inventory.unattributed_spend(store),
    )
    expected = json.loads(invoices.read_text()) if invoices else None

    return report_model.build(
        cur_source=cur_path,
        cur_dialect=ingested.schema.dialect.value,
        line_items=ingested.row_count,
        billing_periods=ingested.billing_periods,
        reconciliation=reconcile.reconcile(
            store, expected_totals=expected, tolerance=tolerance
        ),
        rate_card=ratecard.derive(store),
        coverage=coverage,
        effective_discount=ratecard.effective_discount(store),
        repo_root=str(repo) if repo else None,
    )


@app.command()
def report(
    cur_path: str = typer.Option(..., "--cur", help="CUR location"),
    out: Path = typer.Option(Path("cloudlens-report.xlsx"), "--out"),
    repo: Path | None = typer.Option(None, "--repo", help="Repo root"),
    invoices: Path | None = typer.Option(None, "--invoices"),
    s3_region: str = typer.Option("us-east-1", "--s3-region"),
    tolerance: float = typer.Option(reconcile.DEFAULT_TOLERANCE, "--tolerance"),
):
    """Write the full report as a spreadsheet — the artifact that goes to finance."""
    from cloudlens.report import xlsx

    with Store() as store:
        with console.status("Building report..."):
            built = _assemble(store, cur_path, repo, invoices, s3_region, tolerance)
            path = xlsx.write(built, out)

    console.print(f"\n[bold]Report written[/bold]  {path}")
    console.print(
        f"  {_money(built.total_cost)} covered · "
        f"{built.attributed_fraction * 100:.1f}% attributed · "
        f"{len(built.coverage.unattributed)} open question(s)"
    )
    for caveat in built.caveats:
        colour = {"blocking": "red", "warning": "yellow", "note": "dim"}[caveat.severity]
        console.print(f"  [{colour}]{caveat.severity}:[/{colour}] {caveat.message}")
    if not built.caveats:
        console.print("  [green]No caveats — reconciled, rates measured, code read.[/green]")


@app.command()
def demo(
    out: Path = typer.Option(
        Path(".cloudlens/demo"), "--out", help="Where to write the synthetic CUR"
    ),
):
    """Generate a synthetic CUR and scan it, with no AWS account required.

    The fixture deliberately contains the line item types that break naive
    implementations: Savings Plan covered usage, RI fees, and an enterprise
    discount that makes list pricing wrong.
    """
    from cloudlens.fixtures import repo as repo_fixture
    from cloudlens.fixtures import synth

    path, truth = synth.generate(out)
    repo_path = repo_fixture.generate(out / "repo")
    console.print(f"[dim]Synthetic CUR written to {path}[/dim]")
    console.print(f"[dim]Synthetic IaC repo written to {repo_path}[/dim]")

    invoices = out / "invoices.json"
    invoices.write_text(json.dumps(truth.invoice_totals, indent=2))
    console.print(f"[dim]Ground-truth invoice totals at {invoices}[/dim]")

    scan(cur_path=str(path), invoices=invoices, s3_region="us-east-1",
         tolerance=reconcile.DEFAULT_TOLERANCE, top=15)
    attribute(cur_path=str(path), repo=repo_path, s3_region="us-east-1", ask=5)


if __name__ == "__main__":
    app()
