"""Sharing this with someone else.

The MCP half was always installable from a git URL, because uvx builds the
package. The skill is a file on disk, so it only shares if it travels inside
that package — which is a packaging fact, not a code fact, and the kind that
breaks silently. These tests fail if the skill stops shipping.
"""

from __future__ import annotations

import json
from importlib import resources

from typer.testing import CliRunner

from cloudlens.cli import app

runner = CliRunner()


def test_the_skill_ships_inside_the_package():
    text = resources.files("cloudlens.assets").joinpath("SKILL.md").read_text()
    assert text.startswith("---"), "skill needs its frontmatter to be loadable"
    assert "cloudlens" in text


def test_install_writes_the_skill_where_claude_looks(tmp_path):
    result = runner.invoke(app, ["install", "--skills-dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "cloudlens" / "SKILL.md").read_text().startswith("---")


def test_install_prints_a_config_that_can_be_pasted(tmp_path):
    result = runner.invoke(
        app,
        ["install", "--skills-dir", str(tmp_path), "--from", "git+https://x/y"],
    )
    body = result.output[result.output.index("{"):result.output.rindex("}") + 1]
    entry = json.loads(body)["mcpServers"]["cloudlens"]
    assert entry["command"] == "uvx"
    assert "git+https://x/y" in entry["args"]


def test_install_merges_rather_than_clobbering_an_existing_config(tmp_path):
    config = tmp_path / ".mcp.json"
    config.write_text(json.dumps({"mcpServers": {"other": {"command": "keep-me"}}}))

    runner.invoke(
        app,
        ["install", "--skills-dir", str(tmp_path), "--mcp-config", str(config)],
    )

    servers = json.loads(config.read_text())["mcpServers"]
    assert servers["other"]["command"] == "keep-me"
    assert "cloudlens" in servers


def test_install_refuses_to_overwrite_a_config_it_cannot_parse(tmp_path):
    # Silently replacing someone's broken .mcp.json would lose every other
    # server in it. Better to stop and let them look.
    config = tmp_path / ".mcp.json"
    config.write_text("{not json")

    result = runner.invoke(
        app,
        ["install", "--skills-dir", str(tmp_path), "--mcp-config", str(config)],
    )
    assert result.exit_code == 1
    assert config.read_text() == "{not json"
