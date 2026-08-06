"""Tests for the AI/LLM code analyzer.

The safe fixture matters as much as the broken one: an analyzer that only ever
sees defective code will flag working code too, and a tool that cries wolf on a
correct agent loop gets uninstalled faster than one that misses a finding.
"""

from __future__ import annotations

import ast

import pytest

from cloudlens.analyze import ai
from cloudlens.analyze.findings import Confidence, Risk
from cloudlens.fixtures import aiapp


@pytest.fixture(scope="session")
def app(tmp_path_factory):
    return aiapp.generate(tmp_path_factory.mktemp("aiapp"))


@pytest.fixture
def issues(app):
    return ai.scan(app)


def _scan_source(tmp_path, source: str, name: str = "svc.py"):
    (tmp_path / name).write_text(source)
    return ai.scan(tmp_path)


# --- what it finds ----------------------------------------------------


def test_unbounded_agent_loop_is_found(issues):
    """The defect that produces a surprise invoice rather than a drift."""
    loop = next(i for i in issues if i.rule_id == "agent-no-stopping-condition")
    assert loop.file == "services/agent.py"
    assert loop.risk is Risk.HIGH


def test_missing_output_cap_is_found(issues):
    cap = next(i for i in issues if i.rule_id == "llm-no-output-cap")
    assert cap.file == "services/agent.py"
    assert cap.risk is Risk.MEDIUM


def test_unbounded_retrieval_is_found(issues):
    retrieval = next(i for i in issues if i.rule_id == "rag-unbounded-retrieval")
    assert retrieval.file == "services/rag.py"


def test_line_numbers_point_at_the_defect(app, issues):
    """A finding on the wrong line is barely a finding."""
    for issue in issues:
        lines = (app / issue.file).read_text().splitlines()
        assert 1 <= issue.line <= len(lines)

    loop = next(i for i in issues if i.rule_id == "agent-no-stopping-condition")
    assert (app / loop.file).read_text().splitlines()[loop.line - 1].strip() == "while True:"


# --- what it must NOT find --------------------------------------------


def test_correct_code_produces_nothing(issues):
    """classify.py caps output, bounds retrieval and guards its loop."""
    assert [i for i in issues if "classify" in i.file] == []


def test_counter_guard_with_a_named_limit_is_recognised(tmp_path):
    """Real code compares against a named constant, not a literal."""
    found = _scan_source(
        tmp_path,
        """
import anthropic
client = anthropic.Anthropic()
MAX_TURNS = 5

def go():
    turns = 0
    while True:
        turns += 1
        if turns > MAX_TURNS:
            break
        client.messages.create(model="m", max_tokens=10, messages=[])
""",
    )
    assert [i for i in found if i.rule_id == "agent-no-stopping-condition"] == []


def test_counter_guard_with_a_literal_is_recognised(tmp_path):
    found = _scan_source(
        tmp_path,
        """
import anthropic
client = anthropic.Anthropic()

def go():
    n = 0
    while True:
        n += 1
        if n >= 10:
            return
        client.messages.create(model="m", max_tokens=10, messages=[])
""",
    )
    assert [i for i in found if i.rule_id == "agent-no-stopping-condition"] == []


def test_loop_without_a_model_call_is_ignored(tmp_path):
    """Not every `while True` is an agent loop."""
    found = _scan_source(
        tmp_path,
        """
def poll(queue):
    while True:
        item = queue.get()
        if item is None:
            return
        print(item)
""",
    )
    assert found == []


def test_positional_retrieval_limit_is_recognised(tmp_path):
    found = _scan_source(
        tmp_path, "def a(store, q):\n    return store.similarity_search(q, 5)\n"
    )
    assert found == []


def test_kwargs_splat_is_not_flagged(tmp_path):
    """If we cannot see the arguments, we must not assume the worst."""
    found = _scan_source(
        tmp_path,
        """
import anthropic
client = anthropic.Anthropic()

def go(**options):
    return client.messages.create(**options)
""",
    )
    assert [i for i in found if i.rule_id == "llm-no-output-cap"] == []


def test_bedrock_body_dict_cap_is_recognised(tmp_path):
    """Bedrock passes the cap inside a body dict, not as a kwarg."""
    found = _scan_source(
        tmp_path,
        """
import boto3
bedrock = boto3.client("bedrock-runtime")

def go(prompt):
    return bedrock.invoke_model(
        modelId="m",
        body={"max_tokens": 512, "prompt": prompt},
    )
""",
    )
    assert [i for i in found if i.rule_id == "llm-no-output-cap"] == []


def test_vendored_dependencies_are_skipped(app, issues):
    """Their code is not ours to fix, and flagging it buries real findings."""
    assert all(".venv" not in issue.file for issue in issues)


def test_unparseable_files_are_skipped_silently(app):
    """A file we cannot parse is not a finding."""
    assert all(issue.file.endswith(".py") for issue in ai.scan(app))


# --- model tiering ----------------------------------------------------


def test_no_tiering_finding_when_a_cheap_path_exists(issues):
    """The fixture uses haiku somewhere, so tiering is not a defect."""
    assert [i for i in issues if i.rule_id == "llm-no-model-tiering"] == []


def test_premium_only_codebase_is_flagged(tmp_path):
    found = _scan_source(
        tmp_path,
        """
import anthropic
client = anthropic.Anthropic()

def go(p):
    return client.messages.create(
        model="claude-opus-4-20250514", max_tokens=100, messages=[]
    )
""",
    )
    tiering = next(i for i in found if i.rule_id == "llm-no-model-tiering")
    assert "opus" in tiering.detail


# --- findings are honest about money ----------------------------------


def test_findings_claim_no_saving(issues):
    """The exposure from an unbounded loop is unbounded; inventing a number
    would be exactly the overstatement this product exists to avoid."""
    findings = ai.to_findings(issues, monthly_llm_spend=4_200.0)

    assert findings
    assert all(f.monthly_saving == 0.0 for f in findings)
    assert all(f.confidence is Confidence.BOUNDED for f in findings)


def test_findings_report_exposure_not_savings(issues):
    findings = ai.to_findings(issues, monthly_llm_spend=4_200.0)
    evidence = " ".join(findings[0].evidence)

    assert "$4,200.00/month" in evidence
    assert "not a saving we are claiming" in evidence


def test_findings_without_spend_are_framed_as_defects(issues):
    findings = ai.to_findings(issues, monthly_llm_spend=0.0)
    evidence = " ".join(findings[0].evidence)
    assert "before it costs anything" in evidence


def test_findings_carry_the_five_mandatory_fields(issues):
    for finding in ai.to_findings(issues):
        assert finding.evidence
        assert finding.blast_radius
        assert finding.rollback
        assert finding.failure_statement
        assert finding.fix


def test_findings_cite_a_lens(issues):
    for finding in ai.to_findings(issues):
        assert "Well-Architected" in finding.citation


def test_ai_findings_do_not_inflate_expected_savings(issues):
    """A bounded, zero-saving finding must not move the headline number."""
    from cloudlens.analyze.findings import expected_value

    assert expected_value(ai.to_findings(issues)) == 0.0


# --- spend context ----------------------------------------------------


def test_llm_spend_is_monthly_not_per_period(tmp_path):
    import duckdb

    from cloudlens.ingest import cur
    from cloudlens.store import Store

    path = tmp_path / "bedrock.parquet"
    con = duckdb.connect()
    con.execute(
        f"""
        COPY (
            SELECT '2026-06-01T00:00:00Z' AS "bill_billing_period_start_date",
                   'Usage' AS "line_item_line_item_type",
                   'AmazonBedrock' AS "line_item_product_code",
                   'InputTokenCount' AS "line_item_usage_type",
                   1000.0 AS "line_item_usage_amount",
                   100.0 AS "line_item_unblended_cost"
            UNION ALL
            SELECT '2026-07-01T00:00:00Z', 'Usage', 'AmazonBedrock',
                   'InputTokenCount', 1000.0, 100.0
        ) TO '{path}' (FORMAT PARQUET)
        """
    )
    con.close()

    with Store() as store:
        cur.ingest(store, str(path))
        assert ai.llm_spend(store) == pytest.approx(100.0)  # not 200
