"""Every account you can reach, in one command.

One account per invocation is the wrong unit for anyone holding more than
one. Seven accounts were swept by hand with a shell loop during development,
which is the tell: the tool made the user do the orchestration.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from typer.testing import CliRunner

from cloudlens.cli import app

runner = CliRunner()


def _built(saving):
    finding = MagicMock()
    finding.monthly_saving = saving
    finding.title = "something idle"
    built = MagicMock()
    built.findings = [finding]
    return built


def test_accounts_are_ranked_by_what_is_avoidable():
    """The question is which account to open first."""
    savings = {"small": 10.0, "big": 500.0}

    with patch("cloudlens.collect.permissions.caller", side_effect=lambda profile: f"{profile}-id"), \
         patch("cloudlens.cli._assemble", side_effect=lambda store, *a, **k: _built(savings[k["profile"]])), \
         patch("cloudlens.cli._monthly_spend", return_value=1000.0):
        result = runner.invoke(app, ["sweep", "--profiles", "small,big"])

    assert result.exit_code == 0
    assert result.output.index("big") < result.output.index("small")


def test_an_unreadable_profile_is_named_not_counted_as_clean():
    """Expired SSO is the common case. Dropping it silently would report a
    fleet as cheaper than it is."""
    with patch("cloudlens.collect.permissions.caller",
               side_effect=lambda profile: None if profile == "stale" else "1234"), \
         patch("cloudlens.cli._assemble", side_effect=lambda store, *a, **k: _built(5.0)), \
         patch("cloudlens.cli._monthly_spend", return_value=100.0):
        result = runner.invoke(app, ["sweep", "--profiles", "good,stale"])

    assert "stale" in result.output
    assert "no valid credentials" in result.output
    assert "1 profile(s) could not be read" in result.output


def test_an_account_that_raises_does_not_stop_the_sweep():
    def assemble(store, *a, **k):
        if k["profile"] == "broken":
            raise RuntimeError("AccessDenied on something")
        return _built(7.0)

    with patch("cloudlens.collect.permissions.caller", side_effect=lambda profile: "1234"), \
         patch("cloudlens.cli._assemble", side_effect=assemble), \
         patch("cloudlens.cli._monthly_spend", return_value=100.0):
        result = runner.invoke(app, ["sweep", "--profiles", "broken,fine"])

    assert result.exit_code == 0
    assert "fine" in result.output
    assert "broken" in result.output


def test_no_profiles_configured_says_how_to_configure_one():
    result = runner.invoke(app, ["sweep", "--profiles", " , "])
    assert result.exit_code == 1
    assert "aws configure" in result.output
