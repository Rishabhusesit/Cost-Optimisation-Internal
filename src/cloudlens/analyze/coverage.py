"""Coverage — which of your dollars did we actually look at?

Every cost tool shows you what it found. None of them show you what they never
examined, so a report with three findings reads the same whether it inspected
95% of the bill or 5% of it. That silence is the most misleading thing about
the category: the reader cannot tell the difference between "your account is
clean" and "our rules do not cover your account".

This makes the denominator explicit. Every dollar lands in one of three buckets:

  a finding      a rule examined this spend and found something
  clean          a rule examined this spend and found nothing wrong
  unexamined     no rule looks at this kind of spend at all

The third bucket is the honest one, and it is the one a reader should judge us
on. It is also our own backlog: the largest unexamined line is the next rule
worth writing.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from cloudlens.analyze.engine import Rule, load_rules
from cloudlens.analyze.findings import Finding
from cloudlens.ingest.cur import LINES
from cloudlens.store import Store


@dataclass(frozen=True)
class Segment:
    usage_type: str
    product_code: str | None
    monthly_cost: float
    status: str                 # "finding" | "clean" | "unexamined"
    rules: list[str] = field(default_factory=list)

    @property
    def examined(self) -> bool:
        return self.status != "unexamined"


@dataclass(frozen=True)
class Coverage:
    segments: list[Segment]
    months: int

    @property
    def total(self) -> float:
        return sum(s.monthly_cost for s in self.segments)

    def _sum(self, status: str) -> float:
        return sum(s.monthly_cost for s in self.segments if s.status == status)

    @property
    def with_findings(self) -> float:
        return self._sum("finding")

    @property
    def clean(self) -> float:
        return self._sum("clean")

    @property
    def unexamined(self) -> float:
        return self._sum("unexamined")

    @property
    def examined_fraction(self) -> float:
        total = self.total
        return (total - self.unexamined) / total if total else 0.0

    @property
    def blind_spots(self) -> list[Segment]:
        """Unexamined spend, largest first — the backlog, in priority order."""
        return sorted(
            (s for s in self.segments if s.status == "unexamined"),
            key=lambda s: s.monthly_cost,
            reverse=True,
        )


def analyse(
    store: Store,
    findings: list[Finding],
    *,
    months: int = 1,
    rules: list[Rule] | None = None,
    exclude_periods: tuple[str, ...] = (),
) -> Coverage:
    rules = rules if rules is not None else load_rules()
    months = max(months, 1)

    where = ["net_amortized_cost > 0"]
    if exclude_periods:
        listed = ", ".join(f"'{p}'" for p in exclude_periods)
        where.append(f"billing_period NOT IN ({listed})")

    # The service is the one that spends the most under this usage type, not
    # MAX(product_code) — that picks alphabetically, and "Tax" sorts late
    # enough to end up labelling almost everything.
    rows = store.rows(
        f"""
        WITH per_service AS (
            SELECT usage_type, product_code, SUM(net_amortized_cost) AS cost
            FROM {LINES}
            WHERE {' AND '.join(where)}
            GROUP BY 1, 2
        ),
        dominant AS (
            SELECT usage_type, product_code,
                   ROW_NUMBER() OVER (PARTITION BY usage_type ORDER BY cost DESC) AS rank
            FROM per_service
        )
        SELECT p.usage_type, d.product_code, SUM(p.cost)
        FROM per_service p
        JOIN dominant d ON d.usage_type = p.usage_type AND d.rank = 1
        GROUP BY 1, 2
        ORDER BY 3 DESC
        """
    )

    # A usage type counts as examined when some rule filters on it. Matching is
    # done against the literals the rule searches for rather than by running
    # the query and seeing what comes back — an earlier version did the latter
    # and reported 100% coverage on a Cost Explorer bill, because every
    # resource_id is NULL there and the join matched everything.
    patterns = {rule.id: _patterns(rule) for rule in rules}
    examined: dict[str, list[str]] = {}
    for usage_type, _, _ in rows:
        for rule_id, needles in patterns.items():
            if any(needle.lower() in (usage_type or "").lower() for needle in needles):
                examined.setdefault(usage_type, []).append(rule_id)

    # Findings rarely carry a usage_type of their own — most rules group by
    # resource. A segment counts as flagged when a rule that actually fired is
    # one of the rules that reads this usage type.
    fired = {f.rule_id for f in findings}

    segments = []
    for usage_type, product_code, cost in rows:
        rule_ids = examined.get(usage_type, [])
        matched = [r for r in rule_ids if r in fired]
        if matched:
            status = "finding"
        elif rule_ids:
            status = "clean"
        else:
            status = "unexamined"
        rule_ids = matched or rule_ids
        segments.append(
            Segment(
                usage_type=usage_type or "(none)",
                product_code=product_code,
                monthly_cost=(cost or 0.0) / months,
                status=status,
                rules=rule_ids,
            )
        )

    return Coverage(segments=segments, months=months)


def _patterns(rule: Rule) -> set[str]:
    """The usage-type literals a rule searches for.

    Deliberately conservative. A rule whose filter we cannot read contributes
    nothing, so its spend shows as unexamined — under-claiming coverage is the
    only safe direction to be wrong in.
    """
    import re

    return {
        match.strip("%")
        for match in re.findall(r"usage_type\s+LIKE\s+'%([^%']+)%'", rule.detect)
    }


def match_segments(coverage: Coverage, marker: str) -> list[Segment]:
    return [s for s in coverage.segments if marker in s.usage_type]
