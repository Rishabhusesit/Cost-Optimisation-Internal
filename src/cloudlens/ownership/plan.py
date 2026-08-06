"""Turn recorded answers into changes a human can apply.

The industry's failure is not detection, it is the implementation gap: findings
sit in dashboards and nothing happens. A recorded answer that never reaches the
infrastructure is the same failure in miniature — we would know who owns a
resource while the bill still says "untagged".

So every answer produces something applicable:

  in code      -> the exact tag block to add, with file and line
  not in code  -> the AWS CLI command to tag it directly

We never apply anything. Practitioners were unanimous on this: "recommendations
plus clear reasoning is the safer path", and "don't auto-kill things without
review". We generate; the human merges.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from cloudlens.model.provenance import Attribution
from cloudlens.ownership.answers import Answer, OwnershipFile, Rule

# Tag keys we write. Deliberately conventional rather than clever — these are
# the ones existing FinOps tooling and Cost Explorer already understand.
TEAM_TAG = "Owner"
ENVIRONMENT_TAG = "Environment"

# Services whose CLI tagging verb is not the usual `tag-resource`.
_TAG_COMMANDS = {
    "AmazonEC2": ("ec2", "create-tags --resources {id} --tags {tags_kv}"),
    "AmazonS3": ("s3api", "put-bucket-tagging --bucket {name} --tagging '{tags_json}'"),
    "AmazonRDS": ("rds", "add-tags-to-resource --resource-name {id} --tags {tags_kv}"),
}
_DEFAULT_TAG_COMMAND = ("resourcegroupstaggingapi", "tag-resources --resource-arn-list {id} --tags {tags_map}")


@dataclass(frozen=True)
class TagChange:
    """One applicable change."""

    resource_id: str
    tags: dict[str, str]
    kind: str  # "terraform" | "cli"
    code_path: str | None = None
    code_line: int | None = None
    snippet: str = ""
    rationale: str = ""

    @property
    def where(self) -> str:
        if self.code_path and self.code_line:
            return f"{self.code_path}:{self.code_line}"
        return "not declared in code"


def build(
    attributions: list[Attribution],
    ownership: OwnershipFile,
    *,
    repo_root: str | Path | None = None,
) -> list[TagChange]:
    """One change per resource with a recorded answer but no matching tag."""
    changes: list[TagChange] = []

    for attribution in attributions:
        resource = attribution.resource
        recorded = ownership.resolve(resource.resource_id)
        if recorded is None:
            continue

        entry, how = recorded
        tags = _tags_for(entry)
        if not tags:
            continue

        if _already_tagged(resource.user_tags, tags):
            continue

        # A resource we can find in code gets a code change; otherwise a
        # command, because there is nowhere to put the tag block.
        if attribution.code_path:
            changes.append(
                TagChange(
                    resource_id=resource.resource_id,
                    tags=tags,
                    kind="terraform",
                    code_path=attribution.code_path,
                    code_line=attribution.code_line,
                    snippet=_terraform_snippet(tags),
                    rationale=how,
                )
            )
        else:
            changes.append(
                TagChange(
                    resource_id=resource.resource_id,
                    tags=tags,
                    kind="cli",
                    snippet=_cli_command(resource.product_code, resource.resource_id, tags),
                    rationale=how,
                )
            )

    return changes


def _tags_for(entry: Answer | Rule) -> dict[str, str]:
    tags: dict[str, str] = {}
    if entry.team:
        tags[TEAM_TAG] = entry.team
    if entry.environment:
        tags[ENVIRONMENT_TAG] = entry.environment
    return tags


def _already_tagged(existing: dict[str, str], wanted: dict[str, str]) -> bool:
    """Skip resources already carrying the right values.

    Compared case-insensitively on the key, because AWS tag keys are
    case-sensitive but humans are not, and re-tagging a correctly tagged
    resource is noise in a review.
    """
    lowered = {k.lower(): v for k, v in existing.items()}
    return all(lowered.get(key.lower()) == value for key, value in wanted.items())


def _terraform_snippet(tags: dict[str, str]) -> str:
    body = "\n".join(f'    {key} = "{value}"' for key, value in sorted(tags.items()))
    return f"  tags = {{\n{body}\n  }}"


def _cli_command(product_code: str | None, resource_id: str, tags: dict[str, str]) -> str:
    service, template = _TAG_COMMANDS.get(product_code or "", _DEFAULT_TAG_COMMAND)

    tags_kv = " ".join(
        f"Key={key},Value={value}" for key, value in sorted(tags.items())
    )
    tags_map = " ".join(f"{key}={value}" for key, value in sorted(tags.items()))
    tags_json = (
        "{\"TagSet\":["
        + ",".join(
            f'{{"Key":"{key}","Value":"{value}"}}' for key, value in sorted(tags.items())
        )
        + "]}"
    )
    name = resource_id.rsplit(":", 1)[-1]

    return "aws " + service + " " + template.format(
        id=resource_id, name=name, tags_kv=tags_kv, tags_map=tags_map, tags_json=tags_json
    )


def render(changes: list[TagChange]) -> str:
    """A reviewable plan, in Markdown — suitable for a PR body."""
    if not changes:
        return "No tagging changes required: every recorded answer is already applied.\n"

    in_code = [c for c in changes if c.kind == "terraform"]
    out_of_code = [c for c in changes if c.kind == "cli"]

    lines = [
        "# Ownership tagging plan",
        "",
        f"{len(changes)} resource(s) have a recorded owner that is not yet "
        "reflected in their tags.",
        "",
        "Nothing here has been applied. Review and merge.",
        "",
    ]

    if in_code:
        lines += ["## Declared in code", ""]
        for change in in_code:
            lines += [
                f"### `{change.resource_id}`",
                f"*{change.where}* — {change.rationale}",
                "",
                "```hcl",
                change.snippet,
                "```",
                "",
            ]

    if out_of_code:
        lines += [
            "## Not declared in code",
            "",
            "These resources have no code to change, which is itself worth "
            "noting — they were created outside the IaC workflow.",
            "",
        ]
        for change in out_of_code:
            lines += [
                f"### `{change.resource_id}`",
                f"{change.rationale}",
                "",
                "```bash",
                change.snippet,
                "```",
                "",
            ]

    return "\n".join(lines)
