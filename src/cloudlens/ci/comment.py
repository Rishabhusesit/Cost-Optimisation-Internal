"""The PR comment.

Two halves, and the second is the differentiated one:

  the cost of this change    priced at *your* rates, not list
  what you already left running from the same code

The callback is the part no other tool can produce. Infracost knows the list
price of infrastructure that does not exist yet; cost platforms know the actual
spend of infrastructure that does. Neither knows both, so neither can say "the
last three things you shipped from this module are still idle".

Reaching the engineer at the moment of the decision is the whole point: the
industry's failure is not detection, it is that findings never reach the person
who can act on them.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath

from cloudlens.analyze.findings import Finding
from cloudlens.ci.price import PlanEstimate

MARKER = "<!-- cloudlens -->"


@dataclass(frozen=True)
class Verdict:
    """Whether CI should pass, warn or fail."""

    passed: bool
    reason: str


def related_findings(
    findings: list[Finding], touched_files: set[str], *, same_directory: bool = True
) -> list[Finding]:
    """Existing waste declared by the code this PR touches.

    Matches the exact file, and by default the containing directory too: a
    Terraform module is usually a directory, and waste created by the module
    you are editing is the waste you are best placed to fix.
    """
    if not touched_files:
        return []

    directories = {str(PurePosixPath(f).parent) for f in touched_files}
    related = []
    for finding in findings:
        if not finding.code_path:
            continue
        if finding.code_path in touched_files:
            related.append(finding)
        elif same_directory and str(PurePosixPath(finding.code_path).parent) in directories:
            related.append(finding)
    return sorted(related, key=lambda f: f.monthly_saving, reverse=True)


def decide(
    estimate: PlanEstimate,
    *,
    max_monthly_increase: float | None = None,
) -> Verdict:
    """Gate the build, if a threshold was set.

    Default is no threshold: a cost gate that blocks merges on day one gets
    switched off on day two. Teams should opt in once they trust the numbers.
    """
    if max_monthly_increase is None:
        return Verdict(True, "No cost threshold configured.")

    delta = estimate.monthly_delta
    if delta > max_monthly_increase:
        return Verdict(
            False,
            f"This change adds ${delta:,.2f}/month, above the "
            f"${max_monthly_increase:,.2f} threshold.",
        )
    return Verdict(True, f"Change is ${delta:,.2f}/month, within threshold.")


def render(
    estimate: PlanEstimate,
    related: list[Finding],
    *,
    discount: float | None = None,
    reconciled: bool = False,
    verdict: Verdict | None = None,
) -> str:
    lines = [MARKER, "## Cost impact", ""]

    delta = estimate.monthly_delta
    if estimate.priced:
        direction = "adds" if delta >= 0 else "saves"
        lines.append(
            f"**This change {direction} ${abs(delta):,.2f}/month** "
            f"(${abs(delta) * 12:,.2f}/year)."
        )
        if discount:
            lines.append(
                f"Priced at your negotiated rates — {discount * 100:.1f}% below "
                "public pricing. A list-price estimate would overstate this."
            )
        else:
            lines.append("Priced from rates observed in your own bill.")
    else:
        lines.append("**No priceable cost change detected.**")

    if not reconciled:
        lines.append("")
        lines.append(
            "> These rates have not been reconciled to a real invoice, so treat "
            "the figure as provisional."
        )

    if estimate.priced:
        lines += ["", "| Resource | Change | Usage type | Monthly |", "|---|---|---|---|"]
        for item in sorted(estimate.priced, key=lambda e: -abs(e.monthly_delta)):
            location = (
                f"`{item.change.code_path}:{item.change.code_line}`"
                if item.change.code_path
                else f"`{item.change.address}`"
            )
            lines.append(
                f"| {location} | {item.change.action} | `{item.usage_type}` | "
                f"${item.monthly_delta:,.2f} |"
            )

    if estimate.has_gaps:
        lines += ["", "<details><summary>Not priced</summary>", ""]
        for item in estimate.unpriced + estimate.unsupported:
            lines.append(f"- `{item.change.address}` — {item.note}")
        lines += [
            "",
            "We decline to substitute public pricing for rates we have not "
            "observed in your account, so the figure above excludes these.",
            "</details>",
        ]

    if related:
        total = sum(f.monthly_saving for f in related)
        lines += [
            "",
            "## Already running from this code",
            "",
            f"The code this PR touches has **${total:,.2f}/month** of existing "
            "waste attached to it:",
            "",
        ]
        for finding in related[:5]:
            lines.append(
                f"- **${finding.monthly_saving:,.2f}/month** — {finding.title} "
                f"(`{finding.location}`, {finding.confidence.value})"
            )
        if len(related) > 5:
            lines.append(f"- …and {len(related) - 5} more")
        lines += [
            "",
            "You are better placed to fix these than anyone — you are already "
            "in this file.",
        ]

    if verdict is not None:
        lines += ["", f"{'✅' if verdict.passed else '❌'} {verdict.reason}"]

    lines += ["", "---", "", "<sub>cloudlens · priced from your CUR, not a public price list</sub>"]
    return "\n".join(lines)
