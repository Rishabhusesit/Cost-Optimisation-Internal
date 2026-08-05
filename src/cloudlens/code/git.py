"""Git and CODEOWNERS — the ownership half of provenance rung 1.

Terraform state says *which* code declares a resource. Git says *who wrote it*
and CODEOWNERS says *which team owns that path*. Together they answer "who owns
this?" without depending on tags being present or correct, and without the
90-day ceiling that limits CloudTrail.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path

CODEOWNERS_LOCATIONS = (
    "CODEOWNERS",
    ".github/CODEOWNERS",
    "docs/CODEOWNERS",
    ".gitlab/CODEOWNERS",
)

_COMMENT = re.compile(r"#.*$")


@dataclass(frozen=True)
class Authorship:
    author: str | None
    email: str | None
    committed_at: str | None
    commit: str | None


def _git(root: Path, *args: str, timeout: int = 10) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def is_repo(root: str | Path) -> bool:
    return _git(Path(root), "rev-parse", "--git-dir") is not None


def blame(root: str | Path, file: str | Path, line: int) -> Authorship | None:
    """Who last touched this line."""
    root = Path(root)
    try:
        relative = Path(file).resolve().relative_to(Path(root).resolve())
    except ValueError:
        relative = Path(file)

    out = _git(
        root, "blame", "-L", f"{line},{line}", "--line-porcelain", "--", str(relative)
    )
    if not out:
        return None

    fields: dict[str, str] = {}
    for entry in out.splitlines():
        for key in ("author", "author-mail", "author-time", "committer-time"):
            if entry.startswith(key + " "):
                fields.setdefault(key, entry[len(key) + 1 :].strip())
    commit = out.split(" ", 1)[0] if out else None

    email = (fields.get("author-mail") or "").strip("<>") or None
    return Authorship(
        author=fields.get("author"),
        email=email,
        committed_at=fields.get("author-time"),
        commit=commit[:12] if commit else None,
    )


@dataclass(frozen=True)
class CodeOwners:
    """Parsed CODEOWNERS rules, last matching rule wins (GitHub semantics)."""

    rules: list[tuple[str, list[str]]]

    def owners_for(self, path: str | Path) -> list[str]:
        candidate = str(path).lstrip("./")
        matched: list[str] = []
        for pattern, owners in self.rules:
            if _matches(pattern, candidate):
                matched = owners
        return matched


def load_codeowners(root: str | Path) -> CodeOwners:
    root = Path(root)
    for location in CODEOWNERS_LOCATIONS:
        path = root / location
        if not path.is_file():
            continue
        rules = []
        for raw in path.read_text().splitlines():
            line = _COMMENT.sub("", raw).strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            rules.append((parts[0], parts[1:]))
        return CodeOwners(rules=rules)
    return CodeOwners(rules=[])


def _matches(pattern: str, path: str) -> bool:
    """Approximate CODEOWNERS matching.

    Full gitignore semantics are considerably more involved; this covers the
    forms that appear in practice — a directory prefix, a glob, or a bare name.
    """
    pattern = pattern.lstrip("/")
    if pattern.endswith("/"):
        return path.startswith(pattern) or f"/{pattern}" in f"/{path}"
    if fnmatch(path, pattern) or fnmatch(path, f"{pattern}/*"):
        return True
    if "/" not in pattern:
        return any(fnmatch(part, pattern) for part in path.split("/"))
    return path.startswith(pattern)
