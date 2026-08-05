"""Terraform state and source scanning — provenance rung 1.

State gives the exact mapping from a live resource id/ARN to a Terraform
address. Source scanning turns that address into a file and line, which is what
makes a finding actionable ("infra/orders/main.tf:88") rather than merely true.

Rung 1 matters more than it looks: git history goes back years, while CloudTrail
event history expires after 90 days. For the old, forgotten, unowned resources
that attribution most needs to explain, code is the *only* durable source.

State is parsed as JSON — no HCL parser needed. Source files are scanned with a
targeted regex for `resource "type" "name"` blocks, which is enough to locate a
declaration and avoids taking on a full HCL dependency.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

# Attributes that commonly carry the value the CUR uses as its resource id.
_ID_ATTRIBUTES = ("arn", "id", "bucket", "name", "dbi_resource_id", "cluster_identifier")

# Leading whitespace is [ \t] rather than \s: \s spans newlines, which would
# put the match start on the previous line and report the wrong line number.
_RESOURCE_BLOCK = re.compile(
    r'^[ \t]*resource[ \t]+"(?P<type>[^"]+)"[ \t]+"(?P<name>[^"]+)"[ \t]*\{',
    re.MULTILINE,
)

SKIP_DIRS = {".git", ".terraform", "node_modules", "__pycache__", ".venv", "vendor"}


@dataclass(frozen=True)
class Declaration:
    """A resource block found in source."""

    address: str  # aws_instance.app
    resource_type: str
    name: str
    file: Path
    line: int


@dataclass(frozen=True)
class StateResource:
    """A resource instance recorded in Terraform state."""

    address: str  # module.uat.aws_instance.app[2]
    resource_type: str
    name: str
    module: str | None
    identifiers: set[str]  # every value that might match a CUR resource id


@dataclass(frozen=True)
class CodeIndex:
    """Resource identifier -> where it is declared."""

    by_identifier: dict[str, StateResource]
    declarations: dict[str, Declaration]  # "type.name" -> declaration
    state_files: list[Path]
    source_files: list[Path]

    def lookup(self, resource_id: str) -> tuple[StateResource, Declaration | None] | None:
        state = self.by_identifier.get(resource_id)
        if state is None:
            # CUR sometimes carries a bare name where state holds the ARN, and
            # vice versa; try the ARN's trailing segment.
            tail = resource_id.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
            state = self.by_identifier.get(tail)
        if state is None:
            return None
        return state, self.declarations.get(f"{state.resource_type}.{state.name}")


def build_index(root: str | Path) -> CodeIndex:
    """Scan a repo for Terraform state and resource declarations."""
    root = Path(root)
    state_files = _find(root, ("*.tfstate", "*.tfstate.backup", "terraform.tfstate.json"))
    source_files = _find(root, ("*.tf",))

    by_identifier: dict[str, StateResource] = {}
    for path in state_files:
        for resource in _parse_state(path):
            for identifier in resource.identifiers:
                # First writer wins: primary state beats a .backup copy.
                by_identifier.setdefault(identifier, resource)

    declarations: dict[str, Declaration] = {}
    for path in source_files:
        for declaration in _parse_source(path):
            declarations.setdefault(declaration.address, declaration)

    return CodeIndex(
        by_identifier=by_identifier,
        declarations=declarations,
        state_files=state_files,
        source_files=source_files,
    )


def _find(root: Path, patterns: tuple[str, ...]) -> list[Path]:
    out: list[Path] = []
    for pattern in patterns:
        for path in root.rglob(pattern):
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            if path.is_file():
                out.append(path)
    return sorted(set(out))


def _parse_state(path: Path) -> list[StateResource]:
    try:
        state = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return []

    out = []
    for entry in state.get("resources", []):
        if entry.get("mode") == "data":
            continue
        resource_type = entry.get("type") or ""
        name = entry.get("name") or ""
        module = entry.get("module")

        for index, instance in enumerate(entry.get("instances", [])):
            attributes = instance.get("attributes") or {}
            identifiers = {
                str(attributes[key])
                for key in _ID_ATTRIBUTES
                if attributes.get(key) not in (None, "")
            }
            if not identifiers:
                continue

            address = f"{resource_type}.{name}"
            if module:
                address = f"{module}.{address}"
            if len(entry.get("instances", [])) > 1:
                key = instance.get("index_key", index)
                address = f"{address}[{key}]"

            out.append(
                StateResource(
                    address=address,
                    resource_type=resource_type,
                    name=name,
                    module=module,
                    identifiers=identifiers,
                )
            )
    return out


def _parse_source(path: Path) -> list[Declaration]:
    try:
        text = path.read_text()
    except (OSError, UnicodeDecodeError):
        return []

    out = []
    for match in _RESOURCE_BLOCK.finditer(text):
        line = text.count("\n", 0, match.start()) + 1
        resource_type = match.group("type")
        name = match.group("name")
        out.append(
            Declaration(
                address=f"{resource_type}.{name}",
                resource_type=resource_type,
                name=name,
                file=path,
                line=line,
            )
        )
    return out
