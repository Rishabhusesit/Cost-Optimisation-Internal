"""Turn a finding into a change someone can merge.

The industry's failure is not detection — it is that findings sit in dashboards
and nothing happens. 40% of practitioners name "getting engineers to act" as
their top challenge, and the diagnosis from the field is blunt: "the failure
point isn't the analysis, it's the implementation gap."

That gap is a *confidence* problem, not an information problem. People do not
act because they fear breaking something and are unsure how to undo it. So
every patch ships with the diff, the risk, the blast radius and the rollback in
one place, and nothing is ever applied to AWS. The customer merges.

Patches are declared in the rule TOML, keeping rules as data:

    patch = { kind = "attribute", attribute = "type", from = "gp2", to = "gp3" }
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from pathlib import Path

from cloudlens.analyze.findings import Finding
from cloudlens.fix import hcl


@dataclass(frozen=True)
class Patch:
    finding_id: str
    title: str
    kind: str                # "diff" | "command" | "manual"
    diff: str = ""
    command: str = ""
    file: str | None = None
    line: int | None = None
    risk: str = ""
    blast_radius: str = ""
    rollback: str = ""
    failure_statement: str = ""
    monthly_saving: float = 0.0
    reason_unavailable: str = ""

    @property
    def applicable(self) -> bool:
        return self.kind in ("diff", "command")


def build(
    finding: Finding,
    patch_spec: dict | None,
    *,
    repo_root: str | Path | None = None,
) -> Patch:
    """Generate the change for one finding."""
    common = {
        "finding_id": finding.id,
        "title": finding.title,
        "risk": finding.risk.value,
        "blast_radius": finding.blast_radius,
        "rollback": finding.rollback,
        "failure_statement": finding.failure_statement,
        "monthly_saving": finding.monthly_saving,
        "file": finding.code_path,
        "line": finding.code_line,
    }

    if not patch_spec:
        return Patch(
            kind="manual",
            reason_unavailable=(
                "This finding has no automated patch. The fix is described "
                "above and needs a human decision."
            ),
            **common,
        )

    kind = patch_spec.get("kind")

    if kind == "command":
        # Templates are filled from the finding's own detail columns, the same
        # way evidence and fix text are.
        template = patch_spec.get("command", "")
        # detail already carries resource_id for CUR-derived findings; the
        # finding's own value is the fallback for those built elsewhere.
        values = {"resource_id": finding.resource_id or "", **finding.detail}
        try:
            command = template.format(**values)
        except (KeyError, IndexError, ValueError):
            command = template
        return Patch(kind="command", command=command, **common)

    if kind == "attribute":
        return _attribute_patch(finding, patch_spec, repo_root, common)

    if kind == "tag":
        return _tag_patch(finding, patch_spec, repo_root, common)

    if kind == "append_block":
        return _append_patch(finding, patch_spec, repo_root, common)

    return Patch(
        kind="manual",
        reason_unavailable=f"Unknown patch kind {kind!r}.",
        **common,
    )


def _attribute_patch(
    finding: Finding, spec: dict, repo_root: str | Path | None, common: dict
) -> Patch:
    resolved = _resolve(finding, repo_root)
    if resolved is None:
        return Patch(
            kind="manual",
            reason_unavailable=(
                "This resource is not declared in any Terraform we can see, so "
                "there is no code to change. It was probably created outside "
                "the IaC workflow — which is worth knowing in itself."
            ),
            **common,
        )

    path, source = resolved
    result = hcl.set_attribute(
        source,
        finding.code_line,
        spec["attribute"],
        spec["to"],
        expect=spec.get("from"),
    )
    if result is None:
        return Patch(
            kind="manual",
            reason_unavailable=(
                f"Could not find `{spec['attribute']} = \"{spec.get('from')}\"` "
                "in the declaring block. The code may have changed since the "
                "scan, so we will not guess at an edit."
            ),
            **common,
        )

    edited, edit = result
    return Patch(
        kind="diff",
        diff=_unified(finding.code_path, source, edited),
        line=edit.line,
        **{k: v for k, v in common.items() if k != "line"},
    )


def _tag_patch(
    finding: Finding, spec: dict, repo_root: str | Path | None, common: dict
) -> Patch:
    resolved = _resolve(finding, repo_root)
    if resolved is None:
        return Patch(
            kind="manual",
            reason_unavailable=(
                "This resource is not declared in any Terraform we can see, so "
                "the tag has to be applied by hand or through the console."
            ),
            **common,
        )

    path, source = resolved
    value = str(spec.get("value", "")).format(**finding.detail)
    result = hcl.set_tag(source, finding.code_line, spec["key"], value)
    if result is None:
        return Patch(
            kind="manual",
            reason_unavailable=(
                f"`{spec['key']}` is already set to `{value}` here, so there is "
                "nothing to change."
            ),
            **common,
        )

    edited, edit = result
    return Patch(
        kind="diff",
        diff=_unified(finding.code_path, source, edited),
        line=edit.line,
        **{k: v for k, v in common.items() if k != "line"},
    )


def _append_patch(
    finding: Finding, spec: dict, repo_root: str | Path | None, common: dict
) -> Patch:
    resolved = _resolve(finding, repo_root)
    if resolved is None:
        return Patch(
            kind="manual",
            reason_unavailable="No Terraform file to add the block to.",
            **common,
        )

    path, source = resolved
    block = spec.get("block", "").format(**finding.detail)
    edited, _ = hcl.append_block(source, block)
    return Patch(kind="diff", diff=_unified(finding.code_path, source, edited), **common)


def _resolve(finding: Finding, repo_root: str | Path | None) -> tuple[Path, str] | None:
    if not finding.code_path or not finding.code_line:
        return None
    path = Path(repo_root or ".") / finding.code_path
    if not path.is_file():
        return None
    try:
        return path, path.read_text()
    except (OSError, UnicodeDecodeError):
        return None


def _unified(name: str, before: str, after: str) -> str:
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{name}",
            tofile=f"b/{name}",
            n=3,
        )
    )


def apply(patch: Patch, *, repo_root: str | Path | None = None) -> Path | None:
    """Write the change to the local working copy. Never touches AWS.

    The review gate is git: the customer sees the edit as an unstaged change,
    reviews it and decides whether to commit. We do not stage or commit, and we
    never call a mutating AWS API.
    """
    if patch.kind != "diff" or not patch.file:
        return None

    path = Path(repo_root or ".") / patch.file
    source = path.read_text()
    patched = _apply_unified(source, patch.diff)
    if patched is None:
        return None
    path.write_text(patched)
    return path


def _apply_unified(source: str, diff: str) -> str | None:
    """Apply our own unified diff. Deliberately strict about context."""
    lines = source.splitlines(keepends=True)
    out: list[str] = []
    cursor = 0

    hunks = _parse_hunks(diff)
    if not hunks:
        return None

    for start, removed, added in hunks:
        if lines[start : start + len(removed)] != removed:
            return None  # context drifted; refuse rather than corrupt the file
        out.extend(lines[cursor:start])
        out.extend(added)
        cursor = start + len(removed)

    out.extend(lines[cursor:])
    return "".join(out)


def _parse_hunks(diff: str) -> list[tuple[int, list[str], list[str]]]:
    hunks = []
    lines = diff.splitlines(keepends=True)
    index = 0

    while index < len(lines):
        line = lines[index]
        if not line.startswith("@@"):
            index += 1
            continue

        header = line.split("@@")[1].strip()
        old_start = int(header.split()[0].lstrip("-").split(",")[0]) - 1
        index += 1

        removed: list[str] = []
        added: list[str] = []
        while index < len(lines) and not lines[index].startswith("@@"):
            entry = lines[index]
            if entry.startswith("+"):
                added.append(entry[1:])
            elif entry.startswith("-"):
                removed.append(entry[1:])
            elif entry.startswith(" "):
                removed.append(entry[1:])
                added.append(entry[1:])
            index += 1

        hunks.append((old_start, removed, added))
    return hunks


def render(patches: list[Patch]) -> str:
    """A reviewable plan in Markdown, suitable for a PR body."""
    applicable = [p for p in patches if p.applicable]
    manual = [p for p in patches if not p.applicable]

    lines = ["# Cost fixes", ""]
    if applicable:
        total = sum(p.monthly_saving for p in applicable)
        lines += [
            f"{len(applicable)} change(s) worth **${total:,.2f}/month**. "
            "Nothing has been applied — review and merge.",
            "",
        ]
        for patch in sorted(applicable, key=lambda p: -p.monthly_saving):
            lines += [
                f"## {patch.title}",
                "",
                f"**${patch.monthly_saving:,.2f}/month** · risk: {patch.risk}"
                + (f" · `{patch.file}:{patch.line}`" if patch.file else ""),
                "",
            ]
            if patch.diff:
                lines += ["```diff", patch.diff.rstrip(), "```", ""]
            if patch.command:
                lines += ["```bash", patch.command, "```", ""]
            lines += [
                f"- **Blast radius:** {patch.blast_radius}",
                f"- **Rollback:** {patch.rollback}",
                f"- **If we are wrong:** {patch.failure_statement}",
                "",
            ]

    if manual:
        lines += ["## Needs a human decision", ""]
        for patch in manual:
            lines.append(f"- **{patch.title}** — {patch.reason_unavailable}")
        lines.append("")

    return "\n".join(lines)
