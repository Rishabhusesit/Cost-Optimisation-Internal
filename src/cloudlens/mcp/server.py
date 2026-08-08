"""cloudlens as an MCP server.

The design has argued since v5 that a coding agent is the best place for this:
it already sits in the repo, already holds the developer's credentials, and is
already the thing being asked "why is our bill like this". A CLI makes someone
go and look. An MCP tool lets them ask.

The security story is much shorter than the usual one. AWS's own Agent Toolkit
needs `aws:CalledViaAWSMCP` deny policies so an agent cannot do more than the
human should — because that toolkit can call anything. cloudlens has no write
path at all: no mutating AWS call exists anywhere in the codebase, and the only
file it ever writes is a diff into the caller's own working copy, which they
review with git. There is no privilege to escalate, so there is nothing to
fence off.

Credentials come from the AWS profile already on the machine. Nothing new to
issue, nothing to store, and nothing leaves the host.
"""

from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from typing import Any

from cloudlens.store import Store

SERVER_NAME = "cloudlens"

# Read-only by construction. Stated here so a reviewer can check the claim
# against the tool list rather than taking it on trust.
CAPABILITIES = (
    "Reads the AWS bill (Cost and Usage Report or Cost Explorer).",
    "Reads CloudWatch metrics to see whether resources are actually used.",
    "Reads Free Tier allowances.",
    "Reads local Terraform and git, when a repo path is given.",
    "Writes nothing to AWS. Ever.",
)


def _finding_dict(finding) -> dict[str, Any]:
    """A finding, flattened for an agent to reason about.

    Every field a human would need to decide is included — not just the number.
    An agent that can see the blast radius and the failure statement can weigh
    them; one that only sees a dollar figure will recommend acting on all of it.
    """
    return {
        "id": finding.id,
        "title": finding.title,
        "monthly_saving": round(finding.monthly_saving, 2),
        "annual_saving": round(finding.annual_saving, 2),
        "waste_class": finding.waste_class.value,
        "confidence": finding.confidence.value,
        "risk": finding.risk.value,
        "resource": finding.resource_id,
        "region": finding.region,
        "owner": finding.team or finding.owner,
        "where": finding.location,
        "cites": finding.citation,
        "evidence": list(finding.evidence),
        "fix": finding.fix,
        "blast_radius": finding.blast_radius,
        "rollback": finding.rollback,
        "if_we_are_wrong": finding.failure_statement,
    }


def _guarded(fn):
    """Return an access failure as an answer instead of raising at the agent.

    An MCP tool that throws gives the model a stack trace to interpret. It
    will usually apologise and guess. A named error with a remedy lets it tell
    the user what to grant.
    """
    from functools import wraps

    @wraps(fn)
    def wrapper(*args, **kwargs):
        from cloudlens.ingest.costexplorer import AccessProblem

        try:
            return fn(*args, **kwargs)
        except AccessProblem as problem:
            return json.dumps(
                {"error": "access", "message": str(problem), "findings": []},
                indent=2,
            )

    return wrapper


def _serialise(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    return value


def build_server():
    """Construct the MCP server. Imported lazily so the CLI stays fast."""
    from mcp.server import MCPServer

    mcp = MCPServer(
        name=SERVER_NAME,
        instructions=(
            "Answers questions about AWS cost. Read-only: it can look at the "
            "bill, at CloudWatch and at local Terraform, and it cannot change "
            "anything in AWS. Start with what_is_wasting_money; follow up with "
            "what_was_not_examined, which reports the spend no rule covers, "
            "because a short findings list can mean a clean account or a "
            "narrow ruleset and the caller should be able to tell which."
        ),
    )

    @mcp.tool()
    @_guarded
    def what_is_wasting_money(
        profile: str | None = None,
        cur: str | None = None,
        repo: str | None = None,
    ) -> str:
        """Find avoidable cloud spend on an AWS account.

        Start here. Returns what the account costs, what looks avoidable, and
        for each finding the evidence, the fix, the blast radius and what
        breaks if the finding is wrong.

        profile: AWS profile name. Uses the default credential chain if omitted.
        cur:     Billing export location (s3://... ). Omit to use Cost Explorer,
                 which needs no setup but gives no per-resource detail.
        repo:    Local repo path, to resolve ownership and AI cost defects.
        """
        from cloudlens.cli import _assemble, _complete_periods
        from cloudlens.model import reconcile as _reconcile

        with Store() as store:
            built = _assemble(
                store, cur, repo, None, "us-east-1",
                _reconcile.DEFAULT_TOLERANCE, None,
                cost_explorer=not cur, profile=profile,
            )
            periods = _complete_periods(store)
            spend = (
                sum(total for _, total, _ in periods) / len(periods)
                if periods else None
            )

        priced = [f for f in built.findings if f.monthly_saving > 0]
        headlines = [
            f for f in built.findings
            if f.monthly_saving == 0 and f.risk.value == "high"
        ]

        return json.dumps(
            {
                "monthly_spend": round(spend, 2) if spend else None,
                "spend_is_partial_month": spend is None,
                "avoidable_monthly": round(
                    sum(f.monthly_saving for f in priced), 2
                ),
                "reconciled_to_invoice": built.figures_are_trustworthy,
                "headlines": [_finding_dict(f) for f in headlines],
                "findings": [_finding_dict(f) for f in priced],
                "caveats": [
                    {"severity": c.severity, "message": c.message}
                    for c in built.caveats
                ],
            },
            indent=2,
        )

    @mcp.tool()
    @_guarded
    def what_was_not_examined(
        profile: str | None = None, cur: str | None = None
    ) -> str:
        """Show which spend no rule looks at.

        A report with three findings reads identically whether it inspected 95%
        of the bill or 5%. This is the denominator: every dollar is either
        flagged, checked and clean, or never examined. The unexamined list is
        ordered largest first.
        """
        from cloudlens.analyze import coverage as analysis
        from cloudlens.analyze import trends
        from cloudlens.cli import _assemble
        from cloudlens.model import reconcile as _reconcile

        with Store() as store:
            built = _assemble(
                store, cur, None, None, "us-east-1",
                _reconcile.DEFAULT_TOLERANCE, None,
                cost_explorer=not cur, profile=profile,
            )
            summary = trends.period_summary(store)
            result = analysis.analyse(
                store, built.findings,
                months=max(len([p for p, _, c in summary if c]), 1),
                exclude_periods=tuple(p for p, _, c in summary if not c),
            )

        return json.dumps(
            {
                "monthly_total": round(result.total, 2),
                "flagged": round(result.with_findings, 2),
                "checked_and_clean": round(result.clean, 2),
                "never_examined": round(result.unexamined, 2),
                "examined_fraction": round(result.examined_fraction, 4),
                "blind_spots": [
                    {
                        "monthly_cost": round(s.monthly_cost, 2),
                        "service": s.product_code,
                        "usage_type": s.usage_type,
                    }
                    for s in result.blind_spots[:20]
                ],
            },
            indent=2,
        )

    @mcp.tool()
    @_guarded
    def what_changed(profile: str | None = None, cur: str | None = None) -> str:
        """Explain a bill that moved: growth, the services driving it, and spikes.

        Compares complete billing periods only. A month still running is not
        comparable to a finished one, and reporting it as a decline would be
        the calendar rather than the bill.
        """
        from cloudlens.analyze import trends
        from cloudlens.ingest import costexplorer, cur as cur_ingest

        with Store() as store:
            if cur:
                cur_ingest.ingest(store, cur)
            else:
                costexplorer.ingest(store, profile=profile)

            return json.dumps(
                {
                    "periods": [
                        {
                            "period": period,
                            "total": round(total, 2),
                            "complete": complete,
                        }
                        for period, total, complete in trends.period_summary(store)
                    ],
                    "movers": [
                        {
                            "dimension": m.dimension,
                            "previous": round(m.previous, 2),
                            "current": round(m.current, 2),
                            "delta": round(m.delta, 2),
                        }
                        for m in trends.movers(store)
                    ],
                    "spikes": [
                        {
                            "day": s.day,
                            "dimension": s.dimension,
                            "amount": round(s.amount, 2),
                            "baseline": round(s.baseline, 2),
                        }
                        for s in trends.spikes(store)[:10]
                    ],
                },
                indent=2,
            )

    @mcp.tool()
    @_guarded
    def free_tier_status(profile: str | None = None) -> str:
        """Free Tier allowances and how close this account is to each.

        Not in the bill, so a charge sitting just over an allowance is
        invisible without it — and the saving there is the whole charge.
        """
        from cloudlens.collect import freetier

        allowances = freetier.fetch(profile=profile)
        if not allowances:
            return json.dumps(
                {
                    "available": False,
                    "reason": "No allowances in use, or freetier:GetFreeTierUsage "
                    "is not permitted.",
                },
                indent=2,
            )

        return json.dumps(
            {
                "available": True,
                "summary": freetier.summarise(allowances),
                "allowances": [
                    {
                        "service": a.service,
                        "usage_type": a.usage_type,
                        "used": a.used,
                        "limit": a.limit,
                        "unit": a.unit,
                        "fraction_used": round(a.fraction_used, 4),
                        "expires_on_anniversary": a.expires,
                    }
                    for a in allowances
                ],
            },
            indent=2,
        )

    @mcp.tool()
    @_guarded
    def show_fix(
        finding_id: str,
        repo: str,
        profile: str | None = None,
        cur: str | None = None,
    ) -> str:
        """Generate the change for one finding, as a diff or a command.

        Nothing is applied. The caller reviews and merges. Terraform edits are
        returned as a unified diff against the declaring file; resources not in
        code get the equivalent AWS CLI command instead.
        """
        from cloudlens.cli import _assemble
        from cloudlens.fix import patch as fixer
        from cloudlens.model import reconcile as _reconcile

        with Store() as store:
            built = _assemble(
                store, cur, repo, None, "us-east-1",
                _reconcile.DEFAULT_TOLERANCE, None,
                cost_explorer=not cur, profile=profile,
            )

        finding = next((f for f in built.findings if f.id == finding_id), None)
        if finding is None:
            return json.dumps(
                {
                    "error": f"No finding with id {finding_id!r}.",
                    "available": [f.id for f in built.findings],
                },
                indent=2,
            )

        result = fixer.build(finding, finding.detail.get("_patch"), repo_root=repo)
        return json.dumps(
            {
                "finding": finding_id,
                "kind": result.kind,
                "diff": result.diff or None,
                "command": result.command or None,
                "file": result.file,
                "line": result.line,
                "risk": result.risk,
                "blast_radius": result.blast_radius,
                "rollback": result.rollback,
                "if_we_are_wrong": result.failure_statement,
                "not_available_because": result.reason_unavailable or None,
                "applied": False,
            },
            indent=2,
        )

    @mcp.tool()
    def capabilities() -> str:
        """What this server can and cannot do.

        Worth asking before granting access: the answer is short because the
        tool is read-only by construction rather than by policy.
        """
        return json.dumps(
            {
                "reads": [c for c in CAPABILITIES if not c.startswith("Writes")],
                "writes": "Nothing to AWS. No mutating API call exists in the "
                "codebase. `show_fix` returns a diff for you to review; it does "
                "not apply it.",
                "credentials": "Uses the AWS profile already on this machine. "
                "Nothing new is issued and nothing is stored.",
                "data_handling": "The bill is streamed into memory locally and "
                "never copied or uploaded.",
            },
            indent=2,
        )

    return mcp


def main() -> None:
    # `uvx cloudlens-mcp check` runs *this*, because uvx picks the command
    # matching the package name — so a user reaching for the CLI gets a server
    # that waits on stdin, reads EOF and exits silently having done nothing.
    # Silence looks like a broken install. Say what happened instead.
    import sys

    if len(sys.argv) > 1:
        print(
            f"cloudlens-mcp is the MCP server and takes no arguments; it speaks "
            f"JSON-RPC on stdin.\n\n"
            f"For the command line, ask for the CLI by name:\n"
            f"    uvx --from cloudlens-mcp cloudlens {' '.join(sys.argv[1:])}\n",
            file=sys.stderr,
        )
        raise SystemExit(2)

    build_server().run()
