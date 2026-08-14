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


# Conclusions about the account as a whole, rather than about one resource.
# These deliberately claim no saving: they describe the same money as the
# findings beneath them, so adding both would count it twice.
HEADLINE_RULES = frozenset({"account-appears-dormant", "free-tier-expiry"})

# Stand-ins a rule uses when the bill has no resource id to group by. They are
# not identifiers and must not be shown as though they were.
PLACEHOLDER_IDS = frozenset({"account-wide", "(none)", ""})


@app.command()
def check(
    profile: str | None = typer.Option(None, "--profile", help="AWS profile"),
    cur_path: str | None = typer.Option(
        None, "--cur", help="Billing export, if you have one. Otherwise skip it."
    ),
    repo: Path | None = typer.Option(None, "--repo", help="Repo, if you have one"),
):
    """What is wasting money on this account. One command, plain answer."""
    with Store() as store:
        with console.status("Looking..."):
            built = _assemble(
                store, cur_path, repo, None, "us-east-1",
                reconcile.DEFAULT_TOLERANCE, None,
                cost_explorer=not cur_path, profile=profile,
            )
            # A newly created export contains only the current, partial month.
            # That is the normal first-run state, so fall back to it rather
            # than reporting nothing — but say which it is.
            from cloudlens.analyze import trends as _trends

            summary = _trends.period_summary(store)
            complete = [(p, total) for p, total, done in summary if done]
            if complete:
                spend = sum(total for _, total in complete) / len(complete)
                partial_only = False
            else:
                spend = sum(total for _, total, _ in summary)
                partial_only = bool(summary)

            # What the account is on course to spend, as distinct from what it
            # averaged. Savings are forward-looking — they say what stops being
            # spent from here — so dividing one by a trailing average compares
            # two different periods. On a real account a penalty that began
            # twelve days earlier made the report read "87% of the bill" when
            # the honest share against the run rate was about 43%.
            run_rate = _trends.current_run_rate(store) or spend

    # Three kinds of finding, and conflating them buried the answer.
    #
    # A headline is a conclusion about the whole account — it carries no dollar
    # figure because it describes the same money as everything beneath it.
    # Inferring that from "no saving and high risk" swept in every resource we
    # merely could not price, and five near-identical blocks pushed the real
    # answer off the screen.
    headlines = [f for f in built.findings if f.rule_id in HEADLINE_RULES]
    findings = [f for f in built.findings if f.monthly_saving > 0]
    unpriced = [
        f for f in built.findings
        if f.monthly_saving == 0 and f.rule_id not in HEADLINE_RULES
    ]
    total = sum(f.monthly_saving for f in findings)

    if partial_only:
        console.print(
            f"\n[bold]{_money(spend)} so far this month.[/bold] "
            "[dim]Only a partial month of billing data is available, so this is "
            "not yet a monthly rate.[/dim]"
        )
    else:
        console.print(f"\n[bold]About {_money(spend)} a month.[/bold]")

    for headline in headlines:
        console.print(f"\n[bold red]{headline.title}.[/bold red]")
        for item in headline.evidence[:1]:
            console.print(f"  {item}")
        console.print(f"  [bold]{headline.fix}[/bold]")
        console.print(f"  [dim]{headline.failure_statement}[/dim]")

    if not findings:
        console.print("Nothing obviously wasteful found.")
        console.print(
            "[dim]That is not the same as nothing being wasteful — run "
            "`cloudlens coverage` to see what was never examined.[/dim]"
        )
        return

    denominator = max(spend, run_rate)
    share = (
        f" ({total / denominator * 100:.0f}% of the bill)"
        if denominator > 0 else ""
    )
    console.print(
        f"[bold green]{_money(total)} a month looks avoidable[/bold green]"
        f"{share}.\n"
    )

    for finding in findings:
        console.print(f"[bold]{_money(finding.monthly_saving)}/month[/bold] — {finding.title}")
        # Two findings can share a title and be different resources — a Client
        # VPN endpoint bills per subnet association, so an idle one appears
        # once per association. Naming the resource is what tells them apart.
        # Some rules group by resource and fall back to a placeholder when the
        # bill carries no resource id. Printing "account-wide" in the slot
        # where an ARN goes reads like a resource that does not exist.
        if finding.resource_id and finding.resource_id not in PLACEHOLDER_IDS:
            shown = finding.resource_id
            if len(shown) > 72:
                shown = "…" + shown[-71:]
            console.print(f"  [dim]{shown}[/dim]")
        console.print(f"  Why: {finding.evidence[0]}")
        console.print(f"  Do:  {finding.fix}")
        console.print(f"  [dim]Risk if wrong: {finding.failure_statement}[/dim]\n")

    if unpriced:
        console.print(
            f"[bold]{len(unpriced)} more look idle but could not be priced[/bold] "
            "[dim]— Cost Explorer gives no per-resource cost. Use a billing "
            "export to put figures on these.[/dim]"
        )
        for finding in unpriced[:8]:
            console.print(f"  · {finding.resource_id or finding.title}")
        if len(unpriced) > 8:
            console.print(f"  · …and {len(unpriced) - 8} more")
        console.print()

    _print_since_baseline(built.findings, spend, profile)

    console.print(
        "[dim]Nothing has been changed. These are suggestions.[/dim]"
    )


def _print_since_baseline(findings, spend: float, profile: str | None) -> None:
    """What has changed since a baseline, if one was ever taken."""
    from cloudlens.collect import permissions
    from cloudlens.model import snapshot as snap

    who = permissions.caller(profile=profile)
    if who is None:
        return
    before = snap.read(who.split(" as ")[0])
    if before is None:
        return

    change = snap.compare(
        before, findings, monthly_spend=spend,
        rules_run=sorted({f.rule_id for f in findings}),
    )
    if not (change.resolved or change.appeared or change.unverifiable):
        return

    console.print(
        f"\n[bold]Since {before.taken}[/bold] ({change.days} days)"
    )

    for item in change.resolved:
        console.print(
            f"  [green]gone[/green]  {_money(item.monthly_saving):>10}/mo  "
            f"{item.title}"
        )
    for item in change.appeared:
        console.print(
            f"  [yellow]new[/yellow]   {_money(item.monthly_saving):>10}/mo  "
            f"{item.title}"
        )

    if change.resolved:
        moved = -change.spend_delta
        if change.bill_moved_as_predicted:
            console.print(
                f"\n  The bill fell {_money(moved)}/month against "
                f"{_money(change.predicted)} of findings that went away."
            )
        else:
            console.print(
                f"\n  Those findings are gone, but the bill moved "
                f"{_money(-moved)}/month against {_money(change.predicted)} "
                "predicted. A month holds other decisions too — this is "
                "corroboration, not proof, and here it does not corroborate."
            )

    if change.unverifiable:
        console.print(
            f"\n  [dim]{len(change.unverifiable)} earlier finding(s) cannot be "
            "checked: the rule that found them did not run this time. A "
            "withdrawn permission looks exactly like a fix from here.[/dim]"
        )


@app.command()
def scan(
    cur_path: str | None = typer.Option(
        None, "--cur", help="CUR location: local path, glob, or s3://bucket/prefix"
    ),
    cost_explorer: bool = typer.Option(
        False, "--cost-explorer",
        help="Use Cost Explorer instead. No setup, but aggregates only.",
    ),
    profile: str | None = typer.Option(None, "--profile", help="AWS profile"),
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
    if not cur_path and not cost_explorer:
        console.print("[red]Give --cur, or --cost-explorer to run without setup.[/red]")
        raise typer.Exit(1)

    with Store() as store:
        if cost_explorer:
            from cloudlens.ingest import costexplorer

            with console.status("Querying Cost Explorer..."):
                ingested = costexplorer.ingest(store, profile=profile)
            console.print(
                f"\n[bold]Cost Explorer[/bold]  {ingested.row_count:,} rows · "
                f"{len(ingested.billing_periods)} period(s) · "
                f"{ingested.requests} request(s), ${ingested.api_cost:.2f}"
            )
            console.print("[yellow]Degraded mode.[/yellow] " + " ".join(
                f"[dim]{limit}[/dim]" for limit in ingested.limitations[:1]))
            for limit in ingested.limitations[1:]:
                console.print(f"  [dim]{limit}[/dim]")
        else:
            with console.status("Reading CUR..."):
                ingested = cur.ingest(store, cur_path, s3_region=s3_region)

            console.print(
                f"\n[bold]CUR[/bold]  {ingested.row_count:,} line items · "
                f"{len(ingested.billing_periods)} period(s) · "
                f"dialect [cyan]{ingested.schema.dialect.value}[/cyan]"
            )
        if not cost_explorer and not ingested.schema.has_net_columns:
            console.print(
                "[yellow]No net_* columns present.[/yellow] No enterprise discount "
                "is visible, so derived rates equal public pricing."
            )

        expected = _expected_totals(
            invoices, profile, cost_explorer=cost_explorer
        )
        result = reconcile.reconcile(
            store, expected_totals=expected, tolerance=tolerance
        )
        if cost_explorer and not expected:
            console.print(
                "\n[yellow]Reconciliation skipped.[/yellow] Cost Explorer is "
                "itself the aggregate, so checking it against itself would "
                "prove nothing."
            )
        else:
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
            reconcile.Verdict.IN_PROGRESS: "[dim]month still running[/dim]",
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
    elif result.verdict is reconcile.Verdict.IN_PROGRESS:
        console.print(
            "\n[yellow]Nothing to reconcile yet.[/yellow] Every period is still "
            "running, and the CUR and Cost Explorer refresh at different times, "
            "so an in-flight month differs between them for reasons that have "
            "nothing to do with our arithmetic."
        )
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
        with console.status("Reading the bill..."):
            ingested = _ingest(store, cur_path, s3_region=s3_region, profile=profile)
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
        ingested = _ingest(store, cur_path, s3_region=s3_region, profile=profile)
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
        ingested = _ingest(store, cur_path, s3_region=s3_region, profile=profile)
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


def _complete_periods(store: Store):
    from cloudlens.analyze import trends
    return [(p, total, c) for p, total, c in trends.period_summary(store) if c]


def _expected_totals(
    invoices: Path | None, profile: str | None, *, cost_explorer: bool = False
) -> dict[str, float] | None:
    """What the invoice said, for the gate to check our arithmetic against.

    A hand-written file takes precedence, because someone who typed the number
    off a PDF has the actual invoice and we do not. Failing that we ask AWS,
    which is the change that makes the gate run at all: requiring the file
    meant nobody supplied one and the reconciliation never happened.

    Skipped when Cost Explorer is also the source of our own figures — that
    would be checking a number against itself and calling the agreement proof.
    """
    if invoices:
        return json.loads(invoices.read_text())
    if cost_explorer:
        return None
    from cloudlens.ingest import costexplorer

    return costexplorer.invoice_totals(profile=profile) or None


def _ingest(
    store: Store, cur_path: str | None, *, s3_region: str = "us-east-1",
    profile: str | None = None, cost_explorer: bool = False,
):
    """The one place that decides where billing data comes from.

    Cost Explorer needs no setup and every account already has it, so it is
    what you fall back to when no export was given — not something a user has
    to know to ask for.
    """
    if cost_explorer or not cur_path:
        from cloudlens.ingest import costexplorer
        return costexplorer.ingest(store, profile=profile)
    return cur.ingest(store, cur_path, s3_region=s3_region)


def _assemble(
    store: Store, cur_path: str | None, repo: Path | None, invoices: Path | None,
    s3_region: str, tolerance: float, flow_path: str | None = None,
    cost_explorer: bool = False, profile: str | None = None,
):
    """Run the full pipeline and return the report model."""
    from cloudlens.analyze import engine
    from cloudlens.model import inventory, provenance
    from cloudlens.report import model as report_model

    ingested = _ingest(
        store, cur_path, s3_region=s3_region, profile=profile,
        cost_explorer=cost_explorer,
    )
    # What was actually read, not what was asked for. `cost_explorer` is the
    # flag a user passed; with no --cur we fall back to Cost Explorer anyway,
    # and the reconciliation gate reading the flag instead of the outcome
    # compared Cost Explorer against Cost Explorer and reported "reconciled to
    # invoice: yes". That is the strongest claim in the product passing on a
    # comparison of a number with itself.
    from_cost_explorer = cost_explorer or not cur_path
    source_name = cur_path if not from_cost_explorer else "Cost Explorer"
    resources = inventory.build(store, ingested.schema)
    coverage = provenance.attribute(
        resources,
        repo_root=repo,
        unallocated_pool=inventory.unattributed_spend(store),
    )
    from cloudlens.analyze import commitments as _commitments
    from cloudlens.analyze import generation, idle_infra, lifecycle_gaps, rightsize

    findings = _commitments.analyse(_commitments.fetch(profile=profile))
    findings += engine.run(
        store,
        attributions=coverage.attributions,
        months=max(len(ingested.billing_periods), 1),
    )
    if repo is not None:
        # AI cost defects are source facts, not billing facts, so they need the
        # repo rather than the CUR — and they carry no saving figure (see
        # analyze/ai.py). Contextualised by observed inference spend.
        from cloudlens.analyze import ai

        findings += ai.to_findings(
            ai.scan(repo), monthly_llm_spend=ai.llm_spend(store)
        )

    # The bill says what you are provisioned for. Only CloudWatch says whether
    # anything used it, and those come apart badly on a dormant account.
    from cloudlens.analyze import dormant as dormant_analysis
    from cloudlens.collect import activity as activity_collect

    services = [
        row[0] for row in store.rows(
            f"SELECT DISTINCT product_code FROM cur_lines "
            "WHERE product_code IS NOT NULL AND product_code <> ''"
        )
    ]
    # Region discovery must not abort the run either.
    regions = tuple(
        row[0] for row in store.rows(
            "SELECT DISTINCT region FROM cur_lines "
            "WHERE region IS NOT NULL AND region <> ''"
        )
    )
    if not regions:
        from cloudlens.ingest import costexplorer as _ce
        regions = _ce.active_regions(profile=profile)

    months = max(len(_complete_periods(store)), 1)

    def _optional(label, work):
        """Run an enrichment, or carry on without it.

        Everything here needs a live AWS API. The bill-derived findings do not,
        and losing the whole run to one throttled CloudWatch call would trade a
        complete answer for no answer at all.
        """
        try:
            return work()
        except Exception as exc:  # noqa: BLE001 - degrade, never abort
            console.print(
                f"[yellow]Could not check {label}:[/yellow] "
                f"{type(exc).__name__}. Continuing without it."
            )
            return []

    activities = _optional(
        "service activity",
        lambda: activity_collect.probe(services, profile=profile, regions=regions),
    )
    dormant_findings, dormancy = dormant_analysis.analyse(
        store, activities, months=months
    )
    findings += dormant_findings

    # Per-resource, so a dead instance beside a busy one is not hidden by its
    # service's total.
    findings += _optional(
        "individual resources",
        lambda: dormant_analysis.per_resource(
            store,
            activity_collect.probe_resources(
                services, profile=profile, regions=regions
            ),
            months=months,
            profile=profile,
            regions=regions,
        ),
    )

    # NAT gateways and load balancers bill by the hour and leave no trace in
    # the bill when idle, so nothing that reads only the bill can see them.
    findings += _optional(
        "idle network infrastructure",
        lambda: idle_infra.analyse(
            store,
            idle_infra.probe(profile=profile, regions=regions),
            months=months,
        ),
    )

    # EC2 BoxUsage was the largest unexamined category on every account tested.
    findings += _optional(
        "oversized instances",
        lambda: rightsize.analyse(
            store,
            rightsize.probe(profile=profile, regions=regions),
            months=months,
        ),
    )

    # Things that accumulate because nothing was set to remove them: build
    # residue in ECR, and metrics no alarm reads.
    findings += _optional(
        "lifecycle gaps",
        lambda: lifecycle_gaps.analyse(
            store,
            lifecycle_gaps.probe_ecr(profile=profile, regions=regions),
            lifecycle_gaps.probe_metrics(profile=profile, regions=regions),
            months=months,
        ),
    )

    # Superseded hardware and snapshots of volumes that are gone: the same
    # workload, bought worse, rather than a workload nobody needs.
    findings += _optional(
        "old generations and orphaned snapshots",
        lambda: generation.analyse(
            store,
            generation.probe_snapshots(profile=profile, regions=regions),
            generation.probe_generation(profile=profile, regions=regions),
            months=months,
        ),
    )

    # Free Tier allowances are not in the bill, so a small charge sitting just
    # over one is invisible without them. Free to fetch, and skipped silently
    # if the permission is absent.
    from cloudlens.analyze import freetier as freetier_analysis
    from cloudlens.collect import freetier as freetier_collect

    allowances = freetier_collect.fetch(profile=profile)
    if allowances:
        findings += freetier_analysis.analyse(
            store, allowances, months=max(len(_complete_periods(store)), 1)
        )

    # Usage-shape findings need no repo and no telemetry — they come from the
    # hourly bill. This is what a first engagement can deliver before anyone
    # has agreed to hand over source code.
    from cloudlens.analyze import shape as shape_analysis

    findings += shape_analysis.schedulable(
        store,
        attributions=coverage.attributions,
        months=max(len(ingested.billing_periods), 1),
    )

    if flow_path is not None:
        from cloudlens.analyze import edges
        from cloudlens.ingest import flowlogs

        logs = flowlogs.ingest(store, flow_path)
        if logs.supports_service_edges:
            findings += edges.analyze(
                store, logs,
                attributions=coverage.attributions,
                months=max(len(ingested.billing_periods), 1),
            )
        else:
            console.print(
                "[yellow]Flow logs are missing "
                f"{', '.join(logs.missing_fields)}.[/yellow] Edge costs cannot "
                "be computed — these fields are opt-in when the log is created."
            )
    # Charges that end when a resource does belong in its saving: an endpoint
    # holds public IPv4 addresses, an instance holds volumes, and none of them
    # survive the deletion either.
    from cloudlens.model import attached as _attached

    findings = _attached.apply_to(
        findings, store, profile=profile, months=months, regions=regions
    )

    # Analyzers run independently, so the same spend can be claimed twice.
    # A service's findings must never sum to more than the service costs.
    from cloudlens.analyze import dedupe

    findings, suppressed = dedupe.apply(
        store, findings, months=max(len(_complete_periods(store)), 1)
    )
    for item in suppressed:
        console.print(f"[dim]suppressed {item.finding_id}: {item.reason}[/dim]")

    expected = _expected_totals(
        invoices, profile, cost_explorer=from_cost_explorer
    )

    # Replay each finding against the real bill. A saving proved against
    # history is worth more than any number of confident estimates.
    from cloudlens.analyze import backtest

    card = ratecard.derive(store)
    backtests = backtest.run_all(store, findings, card)

    return report_model.build(
        cur_source=source_name,
        cur_dialect=ingested.schema.dialect.value,
        line_items=ingested.row_count,
        billing_periods=ingested.billing_periods,
        reconciliation=reconcile.reconcile(
            store, expected_totals=expected, tolerance=tolerance
        ),
        rate_card=card,
        coverage=coverage,
        effective_discount=ratecard.effective_discount(store),
        repo_root=str(repo) if repo else None,
        findings=findings,
        backtests=backtests,
    )


@app.command()
def findings(
    cur_path: str | None = typer.Option(None, "--cur", help="CUR location"),
    cost_explorer: bool = typer.Option(False, "--cost-explorer"),
    profile: str | None = typer.Option(None, "--profile"),
    repo: Path | None = typer.Option(None, "--repo", help="Repo root"),
    invoices: Path | None = typer.Option(None, "--invoices"),
    s3_region: str = typer.Option("us-east-1", "--s3-region"),
    top: int = typer.Option(10, "--top"),
    detail: bool = typer.Option(False, "--detail", help="Show evidence and risk"),
    flow_logs: str | None = typer.Option(
        None, "--flow-logs", help="VPC flow logs: path, glob, or s3://"
    ),
):
    """Find waste, priced at your real rates and citing AWS best practices."""
    with Store() as store:
        with console.status("Analysing..."):
            built = _assemble(
                store, cur_path, repo, invoices, s3_region,
                reconcile.DEFAULT_TOLERANCE, flow_logs, cost_explorer, profile,
            )
    _print_findings(built, top=top, detail=detail)


def _print_findings(built, *, top: int, detail: bool) -> None:
    from cloudlens.analyze.findings import by_class

    if not built.findings:
        console.print("\n[green]No findings.[/green] Nothing detectable in this CUR.")
        return

    pessimistic, optimistic = built.saving_bounds
    console.print(
        f"\n[bold]{len(built.findings)} finding(s)[/bold] · expected "
        f"[green]{_money(built.expected_monthly_saving)}/month[/green] "
        f"(range {_money(pessimistic)}–{_money(optimistic)})"
    )
    if not built.figures_are_trustworthy:
        console.print(
            "[yellow]Unverified:[/yellow] these are priced against rates that "
            "have not been reconciled to a real invoice."
        )

    table = Table(header_style="bold")
    table.add_column("Finding", max_width=44)
    table.add_column("Class")
    table.add_column("Monthly", justify="right")
    table.add_column("Conf.")
    table.add_column("Risk")
    table.add_column("Owner")

    for finding in built.findings[:top]:
        table.add_row(
            finding.title,
            finding.waste_class.value,
            _money(finding.monthly_saving),
            finding.confidence.value,
            finding.risk.value,
            (finding.team or finding.owner or "[dim]unowned[/dim]"),
        )
    console.print()
    console.print(table)

    console.print("\n[bold]By waste class[/bold]")
    for waste_class, amount in by_class(built.findings).items():
        console.print(f"  {waste_class.value:<14} {_money(amount):>12}/month")

    if detail:
        for finding in built.findings[:top]:
            console.print(f"\n[bold]{finding.id}[/bold] — {finding.title}")
            console.print(f"  [dim]{finding.citation} · {finding.location}[/dim]")
            for item in finding.evidence:
                console.print(f"    · {item}")
            replay = built.backtests.get(finding.id)
            if replay is not None and replay.ran:
                console.print(f"  [green]Replayed:[/green] {replay.narrative()}")
                for note in replay.caveats:
                    console.print(f"    [dim]{note}[/dim]")
            console.print(f"  [cyan]Fix:[/cyan] {finding.fix}")
            console.print(f"  [yellow]Blast radius:[/yellow] {finding.blast_radius}")
            console.print(f"  [yellow]Rollback:[/yellow] {finding.rollback}")
            console.print(f"  [red]If we are wrong:[/red] {finding.failure_statement}")


@app.command()
def aiscan(
    repo: Path = typer.Option(Path("."), "--repo", help="Repo root"),
    cur_path: str | None = typer.Option(None, "--cur", help="CUR, to show exposure"),
    s3_region: str = typer.Option("us-east-1", "--s3-region"),
):
    """Find AI and LLM cost defects in source code. No model involved."""
    from cloudlens.analyze import ai

    issues = ai.scan(repo)
    spend = 0.0
    if cur_path:
        with Store() as store:
            cur.ingest(store, cur_path, s3_region=s3_region)
            spend = ai.llm_spend(store)

    if not issues:
        console.print("\n[green]No AI cost defects found.[/green]")
        return

    console.print(
        f"\n[bold]{len(issues)} AI cost defect(s)[/bold]"
        + (f" · ${spend:,.2f}/month of inference spend exposed" if spend else "")
    )
    console.print(
        "[dim]These carry no savings figure: the exposure from an unbounded "
        "loop is unbounded by definition.[/dim]\n"
    )

    table = Table(header_style="bold")
    table.add_column("Risk")
    table.add_column("Defect", max_width=46)
    table.add_column("Where")
    for issue in sorted(issues, key=lambda i: -i.risk.rank):
        colour = {"high": "red", "medium": "yellow", "low": "dim"}[issue.risk.value]
        table.add_row(
            f"[{colour}]{issue.risk.value}[/{colour}]",
            issue.title,
            f"{issue.file}:{issue.line}",
        )
    console.print(table)

    for issue in sorted(issues, key=lambda i: -i.risk.rank)[:3]:
        console.print(f"\n[bold]{issue.file}:{issue.line}[/bold] — {issue.title}")
        console.print(f"  [dim]{issue.best_practice}[/dim]")
        for item in issue.evidence:
            console.print(f"    · {item}")
        console.print(f"  [cyan]Fix:[/cyan] {issue.fix}")
        console.print(f"  [red]If we are wrong:[/red] {issue.failure_statement}")


@app.command()
def trends(
    cur_path: str | None = typer.Option(None, "--cur", help="CUR location"),
    cost_explorer: bool = typer.Option(False, "--cost-explorer"),
    profile: str | None = typer.Option(None, "--profile"),
    s3_region: str = typer.Option("us-east-1", "--s3-region"),
    by: str = typer.Option("product_code", "--by", help="product_code | usage_type | region"),
):
    """What changed, what spiked, and what is new. Needs only the bill."""
    from cloudlens.analyze import trends as analysis

    with Store() as store:
        with console.status("Loading..."):
            _ingest(store, cur_path, s3_region=s3_region, profile=profile,
                    cost_explorer=cost_explorer)

        summary = analysis.period_summary(store)
        console.print("\n[bold]Spend by period[/bold]")
        previous = None
        for period, amount, complete in summary:
            if not complete:
                console.print(
                    f"  {period}   {_money(amount):>14}  "
                    "[dim]partial — month still in progress, not comparable[/dim]"
                )
                continue
            change = (
                f"  ({(amount - previous) / previous * 100:+.1f}%)"
                if previous else ""
            )
            console.print(f"  {period}   {_money(amount):>14}{change}")
            previous = amount

        movers = analysis.movers(store, by=by)
        if movers:
            console.print(f"\n[bold]What moved[/bold] (by {by})")
            for mover in movers:
                colour = "red" if mover.delta > 0 else "green"
                console.print(f"  [{colour}]{mover.describe()}[/{colour}]")

        spikes = analysis.spikes(store)
        console.print(f"\n[bold]Spikes[/bold]")
        if spikes:
            for spike in spikes[:10]:
                console.print(f"  [red]{spike.describe()}[/red]")
        else:
            console.print("  [dim]None. No day broke its own trailing pattern.[/dim]")

        arrivals = analysis.new_resources(store)
        if arrivals:
            console.print("\n[bold]New this period[/bold]")
            for resource_id, product, cost, first_seen in arrivals[:10]:
                console.print(
                    f"  {_money(cost):>12}  {product or '—':<16} {resource_id}"
                )


@app.command()
def profile(
    cur_path: str = typer.Option(..., "--cur", help="CUR location"),
    resource: str | None = typer.Option(None, "--resource", help="One resource id"),
    s3_region: str = typer.Option("us-east-1", "--s3-region"),
):
    """Show the weekly usage rhythm, read from the hourly bill."""
    from cloudlens.analyze import shape as analysis

    with Store() as store:
        with console.status("Reading CUR..."):
            cur.ingest(store, cur_path, s3_region=s3_region)
            profiles = analysis.profiles(store)

    profiles = [p for p in profiles if p.active_hours > 0]
    if resource:
        profiles = [p for p in profiles if p.resource_id == resource]
    if not profiles:
        console.print(
            "\n[yellow]No resource has both a provisioning and an activity "
            "signal in this bill,[/yellow] so no shape can be derived. This is "
            "a limit of the data, not a finding."
        )
        return

    for item in profiles[:5]:
        console.print(
            f"\n[bold]{item.resource_id}[/bold]  {item.product_code or ''}"
        )
        console.print(
            f"  billed {item.provisioned_hours:,.0f}h · active {item.active_hours:,}h "
            f"· [yellow]{item.idle_fraction * 100:.0f}% idle[/yellow] · "
            f"{_money(item.provisioned_cost)}"
        )
        console.print()
        for line in analysis.render_heatmap(item).splitlines():
            console.print(f"  {line}")


@app.command()
def freetier(
    profile: str | None = typer.Option(None, "--profile", help="AWS profile"),
    region: str = typer.Option("us-east-1", "--region"),
):
    """Free Tier allowances, and how close this account is to each."""
    from cloudlens.collect import freetier as collect

    with console.status("Reading Free Tier allowances..."):
        allowances = collect.fetch(profile=profile, region=region)

    if not allowances:
        console.print(
            "\n[yellow]No Free Tier data.[/yellow] Either this account has no "
            "allowances in use, or `freetier:GetFreeTierUsage` is not permitted."
        )
        return

    summary = collect.summarise(allowances)
    console.print(
        f"\n[bold]Free Tier[/bold]  {summary['total']} allowance(s) in use · "
        f"{summary['always_free']} always free · "
        f"{summary['twelve_months']} expiring · "
        f"{summary['exceeded']} exceeded"
    )
    if summary["twelve_months"]:
        console.print(
            "[red]Some allowances are 12-month rather than always-free[/red] — "
            "that usage costs nothing today and full price on the anniversary."
        )

    table = Table(header_style="bold")
    table.add_column("Used", justify="right")
    table.add_column("Service")
    table.add_column("Usage type")
    table.add_column("Of allowance", justify="right")
    table.add_column("Kind")

    for a in allowances:
        pct = a.fraction_used * 100
        colour = "red" if a.exceeded else "yellow" if a.approaching else "green"
        table.add_row(
            f"[{colour}]{pct:.0f}%[/{colour}]",
            a.service[:24],
            a.usage_type[:32],
            f"{a.used:,.0f} / {a.limit:,.0f} {a.unit[:12]}",
            a.kind,
        )
    console.print(table)
    console.print(
        "\n[dim]Usage just over an allowance is the cheapest saving there is: "
        "the whole charge disappears when it drops back under.[/dim]"
    )


@app.command()
def coverage(
    cur_path: str | None = typer.Option(None, "--cur", help="CUR location"),
    cost_explorer: bool = typer.Option(False, "--cost-explorer"),
    profile: str | None = typer.Option(None, "--profile"),
    repo: Path | None = typer.Option(None, "--repo"),
    invoices: Path | None = typer.Option(None, "--invoices"),
    s3_region: str = typer.Option("us-east-1", "--s3-region"),
    top: int = typer.Option(12, "--top"),
):
    """Which of your dollars did we actually examine? Including the ones we did not."""
    from cloudlens.analyze import coverage as analysis
    from cloudlens.analyze import trends

    with Store() as store:
        with console.status("Analysing coverage..."):
            built = _assemble(
                store, cur_path, repo, invoices, s3_region,
                reconcile.DEFAULT_TOLERANCE, None, cost_explorer, profile,
            )
            summary = trends.period_summary(store)
            complete = [p for p, _, c in summary if c]
            partial = tuple(p for p, _, c in summary if not c)
            # Excluding partial periods is right when a complete one exists to
            # fall back to. A freshly created billing export contains only the
            # month still running, so excluding it excluded everything and
            # coverage reported nothing at all across zero cost drivers.
            result = analysis.analyse(
                store, built.findings, months=max(len(complete), 1),
                exclude_periods=partial if complete else (),
            )

    total = result.total
    if not total:
        console.print(
            "\n[yellow]No billing data to examine.[/yellow] The bill covers no "
            "period we can read."
        )
        return

    console.print(
        f"\n[bold]Coverage[/bold]  {_money(total)}"
        f"{'/month' if complete else ' so far this month'} examined across "
        f"{len(result.segments)} cost driver(s)"
    )
    if not complete:
        console.print(
            "[dim]Only a partial month is available, so these are running "
            "totals rather than monthly rates.[/dim]"
        )
    for label, amount, colour in (
        ("a rule found something here", result.with_findings, "yellow"),
        ("a rule looked and found nothing", result.clean, "green"),
        ("no rule looks at this at all", result.unexamined, "red"),
    ):
        console.print(
            f"  [{colour}]{_money(amount):>12}[/{colour}]  "
            f"{amount / total * 100:5.1f}%   {label}"
        )

    blind = result.blind_spots[:top]
    if blind:
        console.print(
            "\n[bold]Not examined[/bold]  [dim]largest first — this is the "
            "backlog, in priority order[/dim]"
        )
        table = Table(header_style="bold")
        table.add_column("Monthly", justify="right")
        table.add_column("Share", justify="right")
        table.add_column("Service")
        table.add_column("Usage type")
        for segment in blind:
            table.add_row(
                _money(segment.monthly_cost),
                f"{segment.monthly_cost / total * 100:.1f}%",
                (segment.product_code or "—")[:22],
                segment.usage_type[:40],
            )
        console.print(table)
        console.print(
            "\n[dim]A report showing three findings looks the same whether it "
            "examined 95% of the bill or 5%. This is the difference.[/dim]"
        )


@app.command()
def fix(
    cur_path: str = typer.Option(..., "--cur", help="CUR location"),
    repo: Path = typer.Option(Path("."), "--repo", help="Repo root"),
    finding_id: str | None = typer.Option(
        None, "--id", help="One finding. Omit for every fixable finding."
    ),
    invoices: Path | None = typer.Option(None, "--invoices"),
    flow_logs: str | None = typer.Option(None, "--flow-logs"),
    write: bool = typer.Option(
        False, "--write", help="Edit files in place. Review with git diff."
    ),
    out: Path | None = typer.Option(None, "--out", help="Write the plan here"),
    s3_region: str = typer.Option("us-east-1", "--s3-region"),
):
    """Turn findings into changes you can merge. Never touches AWS."""
    from cloudlens.fix import patch as fixer

    with Store() as store:
        with console.status("Building fixes..."):
            built = _assemble(
                store, cur_path, repo, invoices, s3_region,
                reconcile.DEFAULT_TOLERANCE, flow_logs,
            )

    selected = [f for f in built.findings if finding_id in (None, f.id)]
    if not selected:
        console.print(f"\n[red]No finding with id {finding_id!r}.[/red]")
        raise typer.Exit(1)

    patches = [
        fixer.build(f, f.detail.get("_patch"), repo_root=repo) for f in selected
    ]
    rendered = fixer.render(patches)

    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered)
        console.print(f"Fix plan written to {out}")
    else:
        console.print(rendered)

    if not write:
        applicable = [p for p in patches if p.kind == "diff"]
        if applicable:
            console.print(
                f"\n[dim]{len(applicable)} change(s) not applied. "
                "Re-run with --write to edit the files, then review with "
                "git diff.[/dim]"
            )
        return

    written = [p for p in patches if fixer.apply(p, repo_root=repo)]
    console.print(
        f"\n[bold]{len(written)} file edit(s) written.[/bold] "
        "Nothing was applied to AWS — review with [cyan]git diff[/cyan] and commit."
    )


@app.command()
def ci(
    cur_path: str = typer.Option(..., "--cur", help="CUR location"),
    plan_path: Path = typer.Option(
        ..., "--plan", help="terraform show -json tfplan > plan.json"
    ),
    repo: Path = typer.Option(Path("."), "--repo", help="Repo root"),
    invoices: Path | None = typer.Option(None, "--invoices"),
    out: Path | None = typer.Option(None, "--out", help="Write the comment here"),
    max_increase: float | None = typer.Option(
        None, "--max-monthly-increase", help="Fail the build above this delta"
    ),
    s3_region: str = typer.Option("us-east-1", "--s3-region"),
):
    """Price a Terraform plan at your real rates and comment on the PR."""
    from cloudlens.ci import comment, plan as ci_plan, price

    with Store() as store:
        with console.status("Pricing the plan..."):
            built = _assemble(
                store, cur_path, repo, invoices, s3_region,
                reconcile.DEFAULT_TOLERANCE,
            )
            parsed = ci_plan.locate(ci_plan.parse(plan_path), repo)
            estimate = price.estimate(parsed.priced_changes, built.rate_card)

    related = comment.related_findings(built.findings, parsed.touched_files)
    verdict = comment.decide(estimate, max_monthly_increase=max_increase)
    body = comment.render(
        estimate,
        related,
        discount=built.effective_discount,
        reconciled=built.figures_are_trustworthy,
        verdict=verdict,
    )

    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(body)
        console.print(f"Comment written to {out}")
    else:
        console.print(body)

    if not verdict.passed:
        raise typer.Exit(1)


@app.command()
def report(
    cur_path: str | None = typer.Option(None, "--cur", help="CUR location"),
    cost_explorer: bool = typer.Option(False, "--cost-explorer"),
    profile: str | None = typer.Option(None, "--profile"),
    out: Path = typer.Option(Path("cloudlens-report.xlsx"), "--out"),
    repo: Path | None = typer.Option(None, "--repo", help="Repo root"),
    invoices: Path | None = typer.Option(None, "--invoices"),
    s3_region: str = typer.Option("us-east-1", "--s3-region"),
    tolerance: float = typer.Option(reconcile.DEFAULT_TOLERANCE, "--tolerance"),
    flow_logs: str | None = typer.Option(
        None, "--flow-logs", help="VPC flow logs: path, glob, or s3://"
    ),
):
    """Write the full report as a spreadsheet — the artifact that goes to finance."""
    from cloudlens.report import xlsx

    with Store() as store:
        with console.status("Building report..."):
            built = _assemble(
                store, cur_path, repo, invoices, s3_region, tolerance, flow_logs,
                cost_explorer, profile,
            )
            path = xlsx.write(built, out)

    console.print(f"\n[bold]Report written[/bold]  {path}")
    console.print(
        f"  {_money(built.total_cost)} covered · "
        f"{built.attributed_fraction * 100:.1f}% attributed · "
        f"{len(built.findings)} finding(s) worth "
        f"{_money(built.expected_monthly_saving)}/month"
    )
    for caveat in built.caveats:
        colour = {"blocking": "red", "warning": "yellow", "note": "dim"}[caveat.severity]
        console.print(f"  [{colour}]{caveat.severity}:[/{colour}] {caveat.message}")
    if not built.caveats:
        console.print("  [green]No caveats — reconciled, rates measured, code read.[/green]")


@app.command()
def snapshot(
    profile: str | None = typer.Option(None, "--profile", help="AWS profile"),
    cur_path: str | None = typer.Option(None, "--cur"),
    directory: Path | None = typer.Option(
        None, "--dir", help="Where to keep snapshots. Defaults to ~/.cloudlens."
    ),
):
    """Record what this account looks like today, to check against later.

    Every cost tool projects; none look back. Take this before acting on a
    finding and a later `check` can say whether the bill actually moved —
    which is the only honest answer to "do these numbers materialise".

    Take it now rather than later: a baseline written next month proves
    nothing about this one.
    """
    from cloudlens.collect import permissions
    from cloudlens.model import snapshot as snap

    who = permissions.caller(profile=profile)
    if who is None:
        console.print("[red]No AWS credentials found.[/red]")
        raise typer.Exit(1)
    account = who.split(" as ")[0]

    with Store() as store:
        with console.status("Reading the account..."):
            built = _assemble(
                store, cur_path, None, None, "us-east-1",
                reconcile.DEFAULT_TOLERANCE, None,
                cost_explorer=not cur_path, profile=profile,
            )
            spend = _monthly_spend(store)

    taken = snap.capture(
        built.findings, account=account, monthly_spend=spend,
        rules_run=sorted({f.rule_id for f in built.findings}),
    )
    written = snap.write(taken, directory=directory)

    console.print(
        f"\n[green]Baseline recorded[/green] for {account} — "
        f"{_money(spend)}/month, {len(taken.findings)} finding(s) worth "
        f"{_money(taken.avoidable)}/month"
    )
    console.print(f"[dim]{written}[/dim]")
    console.print(
        "\n[dim]Act on the findings, then run `cloudlens check` again in a "
        "month. It will report what went away and whether the bill moved with "
        "it.[/dim]"
    )


@app.command()
def sweep(
    profiles: str | None = typer.Option(
        None, "--profiles",
        help="Comma-separated AWS profiles. Defaults to every one configured.",
    ),
    top: int = typer.Option(3, "--top", help="Findings to show per account"),
):
    """Every account you can reach, ranked by what is avoidable.

    One account at a time is the wrong unit for anyone holding more than one.
    A consultant on a first engagement, or a platform team with forty
    accounts, wants to know which to open first — and that is a question about
    the fleet, not about any account in it.
    """
    import configparser
    import os

    if profiles:
        names = [p.strip() for p in profiles.split(",") if p.strip()]
    else:
        parser = configparser.ConfigParser()
        parser.read([
            os.path.expanduser("~/.aws/config"),
            os.path.expanduser("~/.aws/credentials"),
        ])
        names = sorted({
            section.replace("profile ", "").strip()
            for section in parser.sections()
            if not section.startswith("sso-session")
        })

    if not names:
        console.print(
            "[red]No AWS profiles found.[/red] Configure one with "
            "[cyan]aws configure --profile NAME[/cyan]."
        )
        raise typer.Exit(1)

    from cloudlens.collect import permissions

    results = []
    unreachable = []
    for name in names:
        who = permissions.caller(profile=name)
        if who is None:
            # Expired SSO and typos are the common cases, and both are the
            # user's to fix. Naming them beats dropping them silently.
            unreachable.append((name, "no valid credentials"))
            continue
        try:
            with console.status(f"Reading {name}..."):
                with Store() as store:
                    built = _assemble(
                        store, None, None, None, "us-east-1",
                        reconcile.DEFAULT_TOLERANCE, None,
                        cost_explorer=True, profile=name,
                    )
                    spend = _monthly_spend(store)
            priced = [f for f in built.findings if f.monthly_saving > 0]
            results.append((name, who, spend, priced))
        except Exception as exc:
            unreachable.append((name, str(exc).split("\n")[0][:60]))

    if not results:
        console.print("[red]No account could be read.[/red]")
        for name, why in unreachable:
            console.print(f"  {name}: {why}")
        raise typer.Exit(1)

    results.sort(key=lambda r: -sum(f.monthly_saving for f in r[3]))

    table = Table(title="Fleet", title_justify="left", header_style="bold")
    table.add_column("Profile")
    table.add_column("Account")
    table.add_column("Spend/mo", justify="right")
    table.add_column("Avoidable/mo", justify="right")
    table.add_column("Share", justify="right")

    total_spend = 0.0
    total_saving = 0.0
    for name, who, spend, priced in results:
        saving = sum(f.monthly_saving for f in priced)
        total_spend += spend
        total_saving += saving
        table.add_row(
            name, who.split(" as ")[0], _money(spend), _money(saving),
            f"{saving / spend * 100:.0f}%" if spend else "—",
        )
    console.print(table)
    console.print(
        f"\n[bold]{_money(total_saving)} a month avoidable across "
        f"{len(results)} account(s)[/bold], of {_money(total_spend)} spent"
        + (f" ({total_saving / total_spend * 100:.0f}%)" if total_spend else "")
    )

    for name, _, _, priced in results:
        if not priced:
            continue
        console.print(f"\n[bold]{name}[/bold]")
        for finding in priced[:top]:
            console.print(
                f"  {_money(finding.monthly_saving):>10}/mo  {finding.title}"
            )

    if unreachable:
        console.print(
            f"\n[yellow]{len(unreachable)} profile(s) could not be read.[/yellow] "
            "Skipped rather than counted as clean:"
        )
        for name, why in unreachable:
            console.print(f"  [dim]{name}: {why}[/dim]")


def _monthly_spend(store: Store) -> float:
    """Complete months if there are any, otherwise the partial one."""
    from cloudlens.analyze import trends

    summary = trends.period_summary(store)
    complete = [total for _, total, done in summary if done]
    if complete:
        return sum(complete) / len(complete)
    return sum(total for _, total, _ in summary)


@app.command()
def doctor(
    profile: str | None = typer.Option(None, "--profile", help="AWS profile"),
    region: str = typer.Option("us-east-1", "--region"),
):
    """Check a credential before trusting a report built with it.

    The tool degrades quietly: a missing permission makes an analyser return
    nothing, which reads exactly like that analyser finding nothing. Run this
    first on any account that is not your own.
    """
    from cloudlens.collect import permissions

    who = permissions.caller(profile=profile)
    if who is None:
        # Every row would say no, which reads as an account that denied
        # everything rather than a laptop that was never set up.
        console.print(
            "\n[red]No AWS credentials found.[/red]\n\n"
            "  Set them up with [cyan]aws configure[/cyan], or for SSO "
            "[cyan]aws sso login --profile NAME[/cyan].\n"
            "  Then pass [cyan]--profile NAME[/cyan] if it is not the default."
        )
        raise typer.Exit(1)

    console.print(f"\n[bold]Credential[/bold]  {who}")

    results = permissions.run(profile=profile, region=region)
    if not results:
        console.print("[red]No credentials found.[/red]")
        raise typer.Exit(1)

    table = Table(title="Permissions", title_justify="left", header_style="bold")
    table.add_column("")
    table.add_column("Action")
    table.add_column("What it buys you")

    for result in results:
        mark = "[green]yes[/green]" if result.granted else (
            "[red]NO[/red]" if result.blocking else "[yellow]no[/yellow]"
        )
        table.add_row(mark, result.check.action, result.check.unlocks)
    console.print(table)

    blocking = [r for r in results if r.blocking]
    missing = [r for r in results if not r.granted and not r.blocking]

    if blocking:
        console.print(
            "\n[red]Cannot run.[/red] Grant "
            + ", ".join(r.check.action for r in blocking)
            + " — without these there is no bill to read."
        )
        raise typer.Exit(1)

    if missing:
        console.print(
            f"\n[yellow]{len(missing)} check(s) will be skipped.[/yellow] The "
            "report will be correct but shorter, and it will say so rather "
            "than presenting a partial answer as a complete one."
        )
    else:
        console.print("\n[green]Everything cloudlens looks at is readable.[/green]")

    console.print(
        "[dim]Every action above is a read. See docs/iam-readonly-role.json "
        "for a policy that grants exactly these and denies the rest.[/dim]"
    )


@app.command()
def install(
    skills_dir: Path = typer.Option(
        Path.home() / ".claude" / "skills", "--skills-dir",
        help="Where Claude Code looks for skills.",
    ),
    mcp_config: Path | None = typer.Option(
        None, "--mcp-config", help="Write the MCP entry into this file too."
    ),
    source: str = typer.Option(
        "", "--from",
        help="Install from somewhere other than PyPI, e.g. a git URL or a checkout.",
    ),
    local: bool = typer.Option(
        False, "--local",
        help="Point the config at this working copy instead of the published package.",
    ),
):
    """Install the Claude skill and register the MCP server.

    The skill ships inside the package, so this runs straight from PyPI with
    nothing cloned and nothing checked out.
    """
    from importlib import resources

    target = skills_dir / "cloudlens"
    target.mkdir(parents=True, exist_ok=True)

    skill = resources.files("cloudlens.assets").joinpath("SKILL.md").read_text()
    (target / "SKILL.md").write_text(skill)
    console.print(f"[green]Skill installed[/green] → {target / 'SKILL.md'}")

    entry = {"mcpServers": {"cloudlens": _server_entry(source, local)}}
    rendered = json.dumps(entry, indent=2)
    if mcp_config:
        existing = {}
        if mcp_config.is_file():
            try:
                existing = json.loads(mcp_config.read_text())
            except json.JSONDecodeError:
                console.print(f"[red]{mcp_config} is not valid JSON.[/red]")
                raise typer.Exit(1)
        existing.setdefault("mcpServers", {}).update(entry["mcpServers"])
        mcp_config.parent.mkdir(parents=True, exist_ok=True)
        mcp_config.write_text(json.dumps(existing, indent=2) + "\n")
        console.print(f"[green]MCP server added[/green] → {mcp_config}")
    else:
        console.print("\nAdd this to .mcp.json (Claude Code) or "
                      ".cursor/mcp.json (Cursor):\n")
        console.print(rendered)

    console.print("\n[dim]Restart Claude Code or Cursor to pick it up.[/dim]")


# What everyone else should get: one argument, no clone, no checkout, and uv
# fetches it on first run. The same shape AWS's own MCP servers use.
PACKAGE = "cloudlens-mcp"


def _server_entry(source: str, local: bool) -> dict:
    """The MCP server config to write.

    Published by default. Working copies are the exception and have to be asked
    for, because a config pointing at a path on this laptop is useless to
    anyone it gets pasted to — and that is what a config is for.
    """
    if local:
        import cloudlens

        root = Path(cloudlens.__file__).resolve().parents[2]
        return {"command": "uv",
                "args": ["run", "--directory", str(root), "cloudlens-mcp"]}
    if source:
        return {"command": "uvx", "args": ["--from", source, "cloudlens-mcp"]}
    return {"command": "uvx", "args": [f"{PACKAGE}@latest"]}


@app.command()
def mcp():
    """Run as an MCP server, so a coding agent can ask instead of you looking."""
    from cloudlens.mcp.server import main

    main()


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
    from cloudlens.fixtures import aiapp, flows
    from cloudlens.fixtures import repo as repo_fixture
    from cloudlens.fixtures import synth

    path, truth = synth.generate(out)
    repo_path = repo_fixture.generate(out / "repo")
    aiapp.generate(repo_path)
    console.print(f"[dim]Synthetic CUR written to {path}[/dim]")
    console.print(f"[dim]Synthetic IaC repo written to {repo_path}[/dim]")

    invoices = out / "invoices.json"
    invoices.write_text(json.dumps(truth.invoice_totals, indent=2))
    console.print(f"[dim]Ground-truth invoice totals at {invoices}[/dim]")

    flow_path = flows.generate_text(out / "flow" / "logs.gz")
    console.print(f"[dim]Synthetic VPC flow logs written to {flow_path}[/dim]")

    # Deliberately not calling the typer commands as functions. Their defaults
    # are OptionInfo sentinels, not values, so any argument left unpassed
    # arrives as a typer object — which surfaced as a ProfileNotFound naming an
    # OptionInfo. This has broken twice; going through the same helpers the
    # commands use avoids the whole class of problem.
    with Store() as store:
        built = _assemble(
            store, str(path), repo_path, invoices, "us-east-1",
            reconcile.DEFAULT_TOLERANCE, str(flow_path),
            cost_explorer=False, profile=None,
        )
        _print_reconciliation(built.reconciliation)
        _print_rate_card(
            built.rate_card, built.effective_discount, built.reconciliation, 10
        )

    _print_findings(built, top=10, detail=False)
    console.print(
        "\n[dim]That was synthetic data. Run "
        "[/dim][cyan]cloudlens check --profile <your-aws-profile>[/cyan]"
        "[dim] against a real account.[/dim]"
    )


def main() -> None:
    """Entry point that turns access failures into sentences.

    A missing Cost Explorer permission is the most likely thing to go wrong on
    a first run, and it used to surface as a botocore traceback — which tells
    the user their tool is broken rather than that their credential is.
    """
    from cloudlens.ingest.costexplorer import AccessProblem

    try:
        app()
    except AccessProblem as problem:
        console.print(f"\n[red]{problem}[/red]")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
