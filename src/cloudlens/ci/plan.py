"""Terraform plan parsing.

Reads `terraform show -json <plan>` output — the supported machine-readable
form, rather than scraping human plan text which changes between releases.

We only care about what the change *costs*, so resources are reduced to the
handful of attributes that drive price: instance type, volume size, engine and
so on.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

# Actions we price. "no-op" and "read" cost nothing; "delete" is a saving.
_PRICED_ACTIONS = {"create", "update", "delete"}


@dataclass(frozen=True)
class PlannedChange:
    address: str          # aws_instance.worker
    resource_type: str    # aws_instance
    name: str
    action: str           # create | update | delete | replace
    before: dict = field(default_factory=dict)
    after: dict = field(default_factory=dict)
    module: str | None = None
    code_path: str | None = None
    code_line: int | None = None

    @property
    def is_creation(self) -> bool:
        return self.action in ("create", "replace")

    @property
    def is_deletion(self) -> bool:
        return self.action == "delete"

    @property
    def attributes(self) -> dict:
        """The state we are moving *to* — empty for a deletion."""
        return self.after if not self.is_deletion else {}


@dataclass(frozen=True)
class Plan:
    changes: list[PlannedChange]
    terraform_version: str | None = None

    @property
    def priced_changes(self) -> list[PlannedChange]:
        return [c for c in self.changes if c.action in _PRICED_ACTIONS or c.action == "replace"]

    @property
    def touched_files(self) -> set[str]:
        return {c.code_path for c in self.changes if c.code_path}


def parse(source: str | Path | dict) -> Plan:
    """Parse plan JSON from a path, a JSON string, or an already-loaded dict."""
    if isinstance(source, dict):
        payload = source
    else:
        text = (
            Path(source).read_text()
            if Path(str(source)).exists()
            else str(source)
        )
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "Could not parse the Terraform plan. Generate it with "
                "`terraform show -json tfplan > plan.json`."
            ) from exc

    if "resource_changes" not in payload:
        raise ValueError(
            "This JSON has no `resource_changes`. It may be state rather than a "
            "plan — use `terraform show -json <planfile>`, not `terraform show -json`."
        )

    changes = []
    for entry in payload.get("resource_changes", []):
        change = entry.get("change") or {}
        actions = change.get("actions") or []
        action = _reduce_actions(actions)
        if action is None:
            continue

        changes.append(
            PlannedChange(
                address=entry.get("address", ""),
                resource_type=entry.get("type", ""),
                name=entry.get("name", ""),
                action=action,
                before=change.get("before") or {},
                after=change.get("after") or {},
                module=entry.get("module_address"),
            )
        )

    return Plan(changes=changes, terraform_version=payload.get("terraform_version"))


def _reduce_actions(actions: list[str]) -> str | None:
    """Terraform expresses a replace as ["delete", "create"]."""
    if not actions or actions == ["no-op"] or actions == ["read"]:
        return None
    if set(actions) == {"delete", "create"}:
        return "replace"
    return actions[0]


def locate(plan: Plan, repo_root: str | Path | None) -> Plan:
    """Attach file and line to each change, by matching declarations in source.

    The plan JSON does not carry source locations, so we reuse the same scan
    that powers the code join. Without this a PR comment can name the resource
    but not the line, which is most of what makes it actionable.
    """
    if repo_root is None:
        return plan

    from cloudlens.code import terraform

    index = terraform.build_index(repo_root)
    located = []
    for change in plan.changes:
        declaration = index.declarations.get(f"{change.resource_type}.{change.name}")
        located.append(
            PlannedChange(
                address=change.address,
                resource_type=change.resource_type,
                name=change.name,
                action=change.action,
                before=change.before,
                after=change.after,
                module=change.module,
                code_path=(
                    str(declaration.file.relative_to(Path(repo_root)))
                    if declaration
                    else None
                ),
                code_line=declaration.line if declaration else None,
            )
        )
    return Plan(changes=located, terraform_version=plan.terraform_version)
