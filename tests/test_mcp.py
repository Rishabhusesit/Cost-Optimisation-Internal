"""Tests for the MCP surface.

Mostly contract tests. An agent reads these tool descriptions and decides what
to do, so a missing field or a misleading name is a correctness problem rather
than a cosmetic one.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from cloudlens.mcp import server


@pytest.fixture(scope="module")
def mcp():
    return server.build_server()


def _tools(mcp):
    return {t.name: t for t in asyncio.run(mcp.list_tools())}


def _call(mcp, name, args=None):
    result = asyncio.run(mcp.call_tool(name, args or {}))
    return json.loads(result.content[0].text)


def test_the_expected_tools_are_exposed(mcp):
    assert set(_tools(mcp)) == {
        "what_is_wasting_money",
        "what_was_not_examined",
        "what_changed",
        "free_tier_status",
        "show_fix",
        "capabilities",
    }


def test_every_tool_explains_itself(mcp):
    """The description is the whole interface an agent sees."""
    for name, tool in _tools(mcp).items():
        assert tool.description, f"{name} has no description"
        assert len(tool.description.strip()) > 40, f"{name}'s description is too thin"


def test_no_tool_name_suggests_it_changes_anything(mcp):
    """An agent picks tools by name. None of these should read as an action."""
    forbidden = ("delete", "apply", "terminate", "stop", "modify", "create", "update")
    for name in _tools(mcp):
        assert not any(word in name for word in forbidden), name


def test_capabilities_states_the_read_only_guarantee(mcp):
    stated = _call(mcp, "capabilities")

    assert "Nothing to AWS" in stated["writes"]
    assert "does not apply it" in stated["writes"]
    assert "never copied or uploaded" in stated["data_handling"]
    assert stated["reads"]


def test_the_fix_tool_says_it_applied_nothing(mcp):
    """The one tool that produces a change must be unambiguous about it."""
    tool = _tools(mcp)["show_fix"]
    assert "Nothing is applied" in tool.description

    missing = _call(mcp, "show_fix", {"finding_id": "nope-001", "repo": "."})
    assert "error" in missing
    assert missing.get("applied") is not True


def test_instructions_point_at_the_coverage_tool(mcp):
    """A short findings list means a clean account or a narrow ruleset, and an
    agent that does not check coverage will report the flattering one."""
    assert "what_was_not_examined" in (mcp.instructions or "")


def test_findings_carry_their_caveats_not_just_a_number():
    """An agent shown only a dollar figure will recommend acting on all of it."""
    from cloudlens.analyze.findings import Confidence, Finding, Risk, WasteClass

    finding = Finding(
        id="x-001", rule_id="r", title="t", waste_class=WasteClass.IDLE,
        monthly_saving=10.0, confidence=Confidence.BOUNDED, risk=Risk.HIGH,
        evidence=["e"], blast_radius="b", rollback="r",
        failure_statement="might be a DR standby", fix="f",
    )
    payload = server._finding_dict(finding)

    for field in ("confidence", "risk", "blast_radius", "rollback", "if_we_are_wrong"):
        assert payload[field], f"{field} must reach the agent"
    assert payload["if_we_are_wrong"] == "might be a DR standby"


# --- the commands must work when nothing is passed --------------------


def test_demo_runs_with_no_arguments(tmp_path):
    """`cloudlens demo` is the first thing in the README, and it crashed on a
    clean install with `ProfileNotFound: <typer.models.OptionInfo object>`.

    Calling a typer command as a plain function gives every unpassed argument
    an OptionInfo sentinel rather than a value. That has broken twice, so the
    check is that the whole command runs end to end with no arguments at all.
    """
    from typer.testing import CliRunner

    from cloudlens.cli import app

    result = CliRunner().invoke(app, ["demo", "--out", str(tmp_path / "demo")])

    assert result.exit_code == 0, result.output
    assert "Traceback" not in result.output
    assert "OptionInfo" not in result.output
    assert "looks avoidable" in result.output or "finding" in result.output


def test_no_command_leaks_a_typer_sentinel(tmp_path):
    """Any command invoked with only its required arguments must not pass an
    OptionInfo through to boto3 or duckdb."""
    from typer.testing import CliRunner

    from cloudlens.cli import app
    from cloudlens.fixtures import synth

    cur_path, _ = synth.generate(tmp_path / "cur")
    runner = CliRunner()

    for args in (
        ["scan", "--cur", str(cur_path)],
        ["attribute", "--cur", str(cur_path)],
        ["trends", "--cur", str(cur_path)],
        ["coverage", "--cur", str(cur_path)],
        ["profile", "--cur", str(cur_path)],
    ):
        result = runner.invoke(app, args)
        assert "OptionInfo" not in result.output, f"{args[0]} leaked a sentinel"
        assert result.exit_code == 0, f"{args[0]} failed: {result.output[-400:]}"
