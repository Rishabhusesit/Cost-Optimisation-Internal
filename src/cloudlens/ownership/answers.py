"""Recorded ownership answers.

When the ladder runs out, we ask a human one precise question. Their answer is
the most reliable source we will ever have — so it must not evaporate. It is
stored **in the repo, as a version-controlled file**, for the same reason the
rest of the design leans on code: git history outlives dashboards, vendor
databases and CloudTrail's 90-day window alike.

Two forms are supported, and the second is where the leverage is:

  answers  — one resource, one owner
  rules    — a pattern, so one human reply covers a whole class of resources
             and the next hundred like it never get asked about again

A practitioner described exactly this loop: see the untagged resource, ask the
owner, "collect the info and do some actions (at least tagging), then provide
the report". This is the durable half of that.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from fnmatch import fnmatch
from pathlib import Path

FILENAME = "cloudlens-ownership.json"
SCHEMA_VERSION = 1


@dataclass(frozen=True)
class Answer:
    """A human's reply about one specific resource."""

    resource_id: str
    team: str | None = None
    owner: str | None = None
    environment: str | None = None
    note: str | None = None
    answered_by: str | None = None
    answered_at: str | None = None
    still_needed: bool | None = None


@dataclass(frozen=True)
class Rule:
    """A pattern that attributes a whole class of resources.

    `match` accepts a glob ("arn:aws:s3:::analytics-*") or, with a "re:" prefix,
    a regular expression. Rules are evaluated in order and the first hit wins,
    so specific rules belong above general ones.
    """

    match: str
    team: str | None = None
    owner: str | None = None
    environment: str | None = None
    note: str | None = None

    def matches(self, resource_id: str) -> bool:
        if self.match.startswith("re:"):
            try:
                return re.search(self.match[3:], resource_id) is not None
            except re.error:
                return False
        return fnmatch(resource_id, self.match)


@dataclass
class OwnershipFile:
    path: Path
    answers: dict[str, Answer] = field(default_factory=dict)
    rules: list[Rule] = field(default_factory=list)

    def resolve(self, resource_id: str) -> tuple[Answer | Rule, str] | None:
        """Return the recorded attribution and how it was matched."""
        direct = self.answers.get(resource_id)
        if direct is not None:
            return direct, "answered directly"
        for rule in self.rules:
            if rule.matches(resource_id):
                return rule, f"matched rule {rule.match!r}"
        return None

    def record(
        self,
        resource_id: str,
        *,
        team: str | None = None,
        owner: str | None = None,
        environment: str | None = None,
        note: str | None = None,
        answered_by: str | None = None,
        still_needed: bool | None = None,
    ) -> Answer:
        answer = Answer(
            resource_id=resource_id,
            team=team,
            owner=owner,
            environment=environment,
            note=note,
            answered_by=answered_by,
            answered_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            still_needed=still_needed,
        )
        self.answers[resource_id] = answer
        return answer

    def add_rule(self, rule: Rule) -> None:
        self.rules.append(rule)

    def save(self) -> Path:
        """Write with stable ordering, so git diffs stay readable."""
        payload = {
            "version": SCHEMA_VERSION,
            "rules": [_clean(asdict(r)) for r in self.rules],
            "answers": [
                _clean(asdict(self.answers[key])) for key in sorted(self.answers)
            ],
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(payload, indent=2) + "\n")
        return self.path


def _clean(data: dict) -> dict:
    """Drop empty fields so the file stays small and reviewable."""
    return {k: v for k, v in data.items() if v is not None}


def load(repo_root: str | Path | None) -> OwnershipFile:
    """Load the ownership file, or return an empty one."""
    if repo_root is None:
        return OwnershipFile(path=Path(FILENAME))

    path = Path(repo_root) / FILENAME
    if not path.is_file():
        return OwnershipFile(path=path)

    try:
        payload = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        raise ValueError(f"{path} is not valid JSON: {exc}") from exc

    version = payload.get("version")
    if version != SCHEMA_VERSION:
        raise ValueError(
            f"{path} has schema version {version!r}, expected {SCHEMA_VERSION}."
        )

    return OwnershipFile(
        path=path,
        answers={
            entry["resource_id"]: Answer(**entry)
            for entry in payload.get("answers", [])
        },
        rules=[Rule(**entry) for entry in payload.get("rules", [])],
    )
