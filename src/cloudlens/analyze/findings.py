"""The Finding type.

Every finding carries five mandatory fields (DESIGN.md 12). None of them are
optional and none default to something bland, because the implementation gap is
a *confidence* problem: teams do not act because they fear breaking something,
not because they lack a list.

    evidence           each item traceable to a CUR line or a file:line
    confidence         measured / derived / bounded — never summed
    blast_radius       what depends on this
    rollback           the exact reverse
    failure_statement  plain English: "if we're wrong, X breaks"

Savings are priced at the customer's own effective rate, never list price.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Confidence(str, Enum):
    """How much weight a dollar figure can carry.

    Deliberately three tiers rather than a score: a number that looks precise
    invites more trust than the underlying data supports.
    """

    MEASURED = "measured"   # priced from the customer's own billing data
    DERIVED = "derived"     # measured rate plus a stated assumption
    BOUNDED = "bounded"     # waste is provable, its size is not

    @property
    def rank(self) -> int:
        return {"measured": 3, "derived": 2, "bounded": 1}[self.value]


class WasteClass(str, Enum):
    """The seven classes from DESIGN.md 2."""

    SIZE = "size"
    PRICE = "price"
    ORPHANED = "orphaned"
    IDLE = "idle"
    ARCHITECTURE = "architecture"
    LIFECYCLE = "lifecycle"
    INTENT = "intent"


class Risk(str, Enum):
    NONE = "none"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"

    @property
    def rank(self) -> int:
        return {"none": 0, "low": 1, "medium": 2, "high": 3}[self.value]


@dataclass(frozen=True)
class Finding:
    id: str
    rule_id: str
    title: str
    waste_class: WasteClass
    monthly_saving: float
    confidence: Confidence
    risk: Risk
    evidence: list[str]
    blast_radius: str
    rollback: str
    failure_statement: str
    fix: str
    resource_id: str | None = None
    region: str | None = None
    lens: str | None = None
    best_practice: str | None = None
    owner: str | None = None
    team: str | None = None
    code_path: str | None = None
    code_line: int | None = None
    detail: dict = field(default_factory=dict)

    @property
    def annual_saving(self) -> float:
        return self.monthly_saving * 12

    @property
    def citation(self) -> str:
        """e.g. 'AWS Well-Architected Framework COST04-BP02'."""
        if self.lens and self.best_practice:
            return f"{self.lens} {self.best_practice}"
        return self.lens or self.best_practice or ""

    @property
    def priority(self) -> float:
        """Rank by (saving x confidence) / risk.

        Confidence multiplies rather than gates: a large bounded finding still
        deserves attention, it just should not outrank a certain one. Risk
        divides, so a safe change beats a dangerous one of equal value.
        """
        return (self.monthly_saving * self.confidence.rank) / (1 + self.risk.rank)

    @property
    def location(self) -> str:
        if self.code_path and self.code_line:
            return f"{self.code_path}:{self.code_line}"
        return self.resource_id or "—"


def expected_value(findings: list[Finding]) -> float:
    """Confidence-weighted total, not the optimistic maximum.

    Vendors quote the sum of everything they found. That number is not a
    forecast, it is a ceiling — and quoting it is how the industry ended up
    with savings claims nobody can verify.
    """
    weights = {Confidence.MEASURED: 1.0, Confidence.DERIVED: 0.8, Confidence.BOUNDED: 0.5}
    return sum(f.monthly_saving * weights[f.confidence] for f in findings)


def bounds(findings: list[Finding]) -> tuple[float, float]:
    """(pessimistic, optimistic) monthly savings."""
    optimistic = sum(f.monthly_saving for f in findings)
    pessimistic = sum(
        f.monthly_saving for f in findings if f.confidence is Confidence.MEASURED
    )
    return pessimistic, optimistic


def by_class(findings: list[Finding]) -> dict[WasteClass, float]:
    out: dict[WasteClass, float] = {}
    for finding in findings:
        out[finding.waste_class] = out.get(finding.waste_class, 0.0) + finding.monthly_saving
    return dict(sorted(out.items(), key=lambda kv: kv[1], reverse=True))
