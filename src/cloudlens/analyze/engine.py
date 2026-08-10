"""The rule engine.

Rules are *data*, not code: a new check is a new file, with no engine change.
That is what lets the Well-Architected Lens catalogue be encoded at all — AWS
publishes 17+ lenses, and hand-writing each best practice as Python would not
scale past the first one. It also means a customer can add internal rules,
mirroring AWS Custom Lenses.

TOML rather than YAML (which DESIGN.md 14 assumed): `tomllib` is in the standard
library from Python 3.11, so the rule format costs no dependency. Rules stay
human-editable and reviewable either way.

Each rule supplies a SQL query returning at minimum a `saving` column. Whatever
else it selects is available to the evidence and fix templates, so the rule
carries its own explanation rather than the engine guessing at one.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from cloudlens.analyze.findings import Confidence, Finding, Risk, WasteClass
from cloudlens.model.provenance import Attribution
from cloudlens.store import Store

RULES_DIR = Path(__file__).parent / "rules"

# A rule that fires on everything is a bug, not a jackpot. If a single rule
# produces more findings than this, we stop and say so rather than flooding a
# report with noise that will get the whole tool ignored.
MAX_FINDINGS_PER_RULE = 500

# Findings below this monthly saving are dropped: they cost more in review time
# than they return, and a long tail of trivia buries the things that matter.
DEFAULT_MIN_SAVING = 1.0


@dataclass(frozen=True)
class Rule:
    id: str
    title: str
    waste_class: WasteClass
    detect: str
    fix: str
    blast_radius: str
    rollback: str
    failure_statement: str
    confidence: Confidence = Confidence.MEASURED
    risk: Risk = Risk.LOW
    lens: str | None = None
    best_practice: str | None = None
    evidence: list[str] = field(default_factory=list)
    enabled: bool = True
    patch: dict | None = None
    counterfactual: dict | None = None

    @classmethod
    def from_dict(cls, data: dict, *, source: Path) -> "Rule":
        missing = {
            "id", "title", "waste_class", "detect", "fix",
            "blast_radius", "rollback", "failure_statement",
        } - data.keys()
        if missing:
            raise ValueError(
                f"{source.name}: rule {data.get('id', '<no id>')!r} is missing "
                f"required field(s): {', '.join(sorted(missing))}. "
                "Every finding must carry its own evidence, blast radius, "
                "rollback and failure statement."
            )
        return cls(
            id=data["id"],
            title=data["title"],
            waste_class=WasteClass(data["waste_class"]),
            detect=data["detect"],
            fix=data["fix"],
            blast_radius=data["blast_radius"],
            rollback=data["rollback"],
            failure_statement=data["failure_statement"],
            confidence=Confidence(data.get("confidence", "measured")),
            risk=Risk(data.get("risk", "low")),
            lens=data.get("lens"),
            best_practice=data.get("best_practice"),
            evidence=list(data.get("evidence", [])),
            enabled=data.get("enabled", True),
            patch=data.get("patch"),
            counterfactual=data.get("counterfactual"),
        )


def load_rules(directory: str | Path | None = None) -> list[Rule]:
    """Load every rule from a directory of TOML files."""
    directory = Path(directory) if directory else RULES_DIR
    rules: list[Rule] = []
    seen: dict[str, Path] = {}

    for path in sorted(directory.glob("*.toml")):
        payload = tomllib.loads(path.read_text())
        for entry in payload.get("rule", []):
            rule = Rule.from_dict(entry, source=path)
            if rule.id in seen:
                raise ValueError(
                    f"Duplicate rule id {rule.id!r} in {path.name}; "
                    f"already defined in {seen[rule.id].name}."
                )
            seen[rule.id] = path
            rules.append(rule)
    return rules


class UnrunnableRule(RuntimeError):
    """A rule that could not execute against this particular bill.

    Almost always a column the bill does not carry — Cost Explorer and the two
    CUR dialects expose different fields, so a rule valid on one is not
    necessarily valid on another.
    """


# Rules skipped by the most recent run, as (rule_id, reason). Read by the
# caller so an incomplete run can say so instead of looking like a clean one.
skipped: list[tuple[str, str]] = []


def run(
    store: Store,
    *,
    rules: list[Rule] | None = None,
    attributions: list[Attribution] | None = None,
    months: int = 1,
    min_saving: float = DEFAULT_MIN_SAVING,
) -> list[Finding]:
    """Execute every enabled rule and return findings, highest priority first.

    `months` divides savings into a monthly figure: a CUR covering two billing
    periods would otherwise report twice the real monthly saving.
    """
    rules = rules if rules is not None else load_rules()
    owners = _owner_index(attributions or [])
    findings: list[Finding] = []
    skipped.clear()

    for rule in rules:
        if not rule.enabled:
            continue
        try:
            findings.extend(
                _run_rule(store, rule, owners, months=months, min_saving=min_saving)
            )
        except UnrunnableRule as reason:
            # One rule asking for a column this bill does not carry used to
            # abort every other rule with it, so a single unsupported service
            # returned an empty report rather than a shorter one. Recorded
            # rather than swallowed: coverage must not count a rule that never
            # ran as having looked.
            skipped.append((rule.id, str(reason)))

    return sorted(findings, key=lambda f: f.priority, reverse=True)


def _run_rule(
    store: Store,
    rule: Rule,
    owners: dict[str, Attribution],
    *,
    months: int,
    min_saving: float,
) -> list[Finding]:
    try:
        cursor = store.sql(rule.detect)
        columns = [d[0] for d in cursor.description]
        rows = cursor.fetchall()
    except Exception as exc:  # noqa: BLE001 - a broken rule must not stop the run
        raise UnrunnableRule(
            f"Rule {rule.id!r} failed to execute: {exc}"
        ) from exc

    if "saving" not in columns:
        raise ValueError(
            f"Rule {rule.id!r} must select a 'saving' column; got {columns}."
        )
    if len(rows) > MAX_FINDINGS_PER_RULE:
        raise ValueError(
            f"Rule {rule.id!r} matched {len(rows)} resources, above the "
            f"{MAX_FINDINGS_PER_RULE} limit. A rule this broad is almost "
            "certainly wrong; narrow its detect query."
        )

    findings = []
    for index, row in enumerate(rows, start=1):
        values = dict(zip(columns, row))
        # Divide by the periods this finding's own usage appeared in, not by
        # every period in the bill. A charge that started recently did not
        # exist in the earlier months, and averaging it over them understates
        # what it costs from here on.
        #
        # Found on a real account: an EKS cluster crossed into extended
        # support twelve days before the run, and $108 of penalty billed in
        # nine days was reported as $55/month. The ongoing rate is about $365.
        # Understating is a smaller sin than overstating and still wrong — it
        # is the difference between a finding somebody acts on this week and
        # one they file.
        own_periods = values.get("periods")
        divisor = (
            int(own_periods)
            if isinstance(own_periods, (int, float)) and own_periods >= 1
            else months
        )
        saving = (values.get("saving") or 0.0) / max(min(divisor, months), 1)
        if saving < min_saving:
            continue

        resource_id = values.get("resource_id")
        attribution = owners.get(resource_id) if resource_id else None

        findings.append(
            Finding(
                id=f"{rule.id}-{index:03d}",
                rule_id=rule.id,
                title=_fill(rule.title, values),
                waste_class=rule.waste_class,
                monthly_saving=saving,
                confidence=rule.confidence,
                risk=rule.risk,
                evidence=[_fill(item, values) for item in rule.evidence],
                blast_radius=_fill(rule.blast_radius, values),
                rollback=_fill(rule.rollback, values),
                failure_statement=_fill(rule.failure_statement, values),
                fix=_fill(rule.fix, values),
                resource_id=resource_id,
                region=values.get("region"),
                lens=rule.lens,
                best_practice=rule.best_practice,
                owner=attribution.owner if attribution else None,
                team=attribution.team if attribution else None,
                code_path=attribution.code_path if attribution else None,
                code_line=attribution.code_line if attribution else None,
                detail={
                    **values,
                    **({"_patch": rule.patch} if rule.patch else {}),
                    **(
                        {"_counterfactual": rule.counterfactual}
                        if rule.counterfactual
                        else {}
                    ),
                },
            )
        )
    return findings


def _owner_index(attributions: list[Attribution]) -> dict[str, Attribution]:
    return {a.resource.resource_id: a for a in attributions}


def _fill(template: str, values: dict) -> str:
    """Render a rule template.

    A missing key leaves the placeholder visible rather than raising: a rule
    with a typo should produce an obviously wrong string a reviewer will catch,
    not crash a whole scan.
    """
    try:
        return template.format(**values)
    except (KeyError, IndexError, ValueError):
        return template
