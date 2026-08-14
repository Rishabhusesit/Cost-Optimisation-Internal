"""What the account looked like on a day, so a later run can check.

Every cost tool projects. None look back. The claim worth making is not "you
could save $159.51" but:

    You deleted the Client VPN on 14 August. September's invoice was $159.51
    lower, and here are the line items.

That needs a record taken before the change, which is why this exists now
rather than when it would first be read: a baseline written next month proves
nothing about this one.

Two things it deliberately refuses to conclude.

A finding that has gone is not proof it was fixed. It also disappears when a
permission is withdrawn, when a rule is rewritten, or when a metric stops
being published — and those look identical from here. So the diff reports what
changed and names what could explain it other than action.

A bill that fell is not proof this tool caused it. Spend moves for reasons
nobody recorded. The honest statement pairs the two: the finding is gone and
the bill moved by roughly its size.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

# One file per account, because that is the unit somebody acts on.
DEFAULT_DIR = Path.home() / ".cloudlens" / "snapshots"

# Below this a difference is noise: rounding, a partial month, an hour's drift
# between AWS pipelines.
MATERIAL = 0.50


@dataclass(frozen=True)
class Recorded:
    rule_id: str
    resource_id: str
    monthly_saving: float
    title: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.rule_id, self.resource_id or "")


@dataclass(frozen=True)
class Snapshot:
    taken: str
    account: str
    monthly_spend: float
    findings: list[Recorded] = field(default_factory=list)
    # The checks that ran. A finding absent from a later run means nothing if
    # the rule that produced it was not among those that ran.
    rules_run: list[str] = field(default_factory=list)

    @property
    def avoidable(self) -> float:
        return sum(f.monthly_saving for f in self.findings)


def path_for(account: str, directory: Path | None = None) -> Path:
    return (directory or DEFAULT_DIR) / f"{account}.json"


def write(snapshot: Snapshot, *, directory: Path | None = None) -> Path:
    target = path_for(snapshot.account, directory)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({
        "taken": snapshot.taken,
        "account": snapshot.account,
        "monthly_spend": snapshot.monthly_spend,
        "rules_run": snapshot.rules_run,
        "findings": [
            {
                "rule_id": f.rule_id,
                "resource_id": f.resource_id,
                "monthly_saving": f.monthly_saving,
                "title": f.title,
            }
            for f in snapshot.findings
        ],
    }, indent=2) + "\n")
    return target


def read(account: str, *, directory: Path | None = None) -> Snapshot | None:
    target = path_for(account, directory)
    if not target.is_file():
        return None
    try:
        raw = json.loads(target.read_text())
    except (json.JSONDecodeError, OSError):
        return None

    return Snapshot(
        taken=raw.get("taken", ""),
        account=raw.get("account", account),
        monthly_spend=float(raw.get("monthly_spend") or 0.0),
        rules_run=list(raw.get("rules_run") or []),
        findings=[
            Recorded(
                rule_id=item.get("rule_id", ""),
                resource_id=item.get("resource_id", ""),
                monthly_saving=float(item.get("monthly_saving") or 0.0),
                title=item.get("title", ""),
            )
            for item in raw.get("findings") or []
        ],
    )


def capture(findings, *, account: str, monthly_spend: float,
            rules_run: list[str], taken: str | None = None) -> Snapshot:
    return Snapshot(
        taken=taken or date.today().isoformat(),
        account=account,
        monthly_spend=monthly_spend,
        rules_run=sorted(set(rules_run)),
        findings=[
            Recorded(
                rule_id=f.rule_id,
                resource_id=f.resource_id or "",
                monthly_saving=float(f.monthly_saving),
                title=f.title,
            )
            for f in findings if f.monthly_saving > 0
        ],
    )


@dataclass(frozen=True)
class Change:
    resolved: list[Recorded]
    appeared: list[Recorded]
    remaining: list[Recorded]
    unverifiable: list[Recorded]
    spend_delta: float
    predicted: float
    days: int

    @property
    def bill_moved_as_predicted(self) -> bool:
        """Did the bill fall by roughly what the resolved findings claimed?

        Roughly, because a month contains other decisions. This is corroboration
        rather than proof, and it is reported as such.
        """
        if self.predicted < MATERIAL:
            return False
        return -self.spend_delta >= self.predicted * 0.5


def compare(before: Snapshot, findings, *, monthly_spend: float,
            rules_run: list[str], today: str | None = None) -> Change:
    """What changed since the baseline, and what that does and does not prove."""
    ran = set(rules_run)
    now = {(f.rule_id, f.resource_id or ""): f for f in findings
           if f.monthly_saving > 0}

    resolved, unverifiable = [], []
    for item in before.findings:
        if item.key in now:
            continue
        # A finding cannot be called fixed if the check that found it did not
        # run this time — a withdrawn permission looks exactly like success.
        (resolved if item.rule_id in ran else unverifiable).append(item)

    appeared = [
        Recorded(f.rule_id, f.resource_id or "", float(f.monthly_saving), f.title)
        for key, f in now.items()
        if key not in {i.key for i in before.findings}
    ]
    remaining = [
        Recorded(f.rule_id, f.resource_id or "", float(f.monthly_saving), f.title)
        for key, f in now.items()
        if key in {i.key for i in before.findings}
    ]

    days = 0
    try:
        days = (date.fromisoformat(today or date.today().isoformat())
                - date.fromisoformat(before.taken)).days
    except ValueError:
        pass

    return Change(
        resolved=sorted(resolved, key=lambda r: -r.monthly_saving),
        appeared=sorted(appeared, key=lambda r: -r.monthly_saving),
        remaining=sorted(remaining, key=lambda r: -r.monthly_saving),
        unverifiable=unverifiable,
        spend_delta=monthly_spend - before.monthly_spend,
        predicted=sum(r.monthly_saving for r in resolved),
        days=days,
    )
