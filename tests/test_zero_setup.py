"""Every command has to work on an account that has set up nothing.

Cost Explorer needs no configuration and every account has it. A billing
export is a deliberate act somebody has to perform, so on day one there is
never one — which made "works without a CUR" the normal case rather than the
fallback. Most commands crashed there, because the flag selecting Cost Explorer
defaulted to off and only `check` overrode it.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from cloudlens.cli import _ingest
from cloudlens.store import Store


@pytest.fixture
def store():
    with Store() as s:
        yield s


def test_no_export_means_cost_explorer(store):
    with patch("cloudlens.ingest.costexplorer.ingest") as ce, \
         patch("cloudlens.ingest.cur.ingest") as from_cur:
        _ingest(store, None, profile="p")

    ce.assert_called_once()
    from_cur.assert_not_called()


def test_an_export_is_used_when_given(store):
    with patch("cloudlens.ingest.costexplorer.ingest") as ce, \
         patch("cloudlens.ingest.cur.ingest") as from_cur:
        _ingest(store, "s3://bucket/prefix/")

    from_cur.assert_called_once()
    ce.assert_not_called()


def test_cost_explorer_can_be_forced_over_an_export(store):
    with patch("cloudlens.ingest.costexplorer.ingest") as ce, \
         patch("cloudlens.ingest.cur.ingest") as from_cur:
        _ingest(store, "s3://bucket/prefix/", cost_explorer=True)

    ce.assert_called_once()
    from_cur.assert_not_called()


@pytest.mark.parametrize(
    "command", ["check", "coverage", "findings", "trends", "attribute", "ask"]
)
def test_commands_do_not_reach_the_cur_reader_without_an_export(command):
    """The crash was a CUR read with a path of None. Prove none happens."""
    from typer.testing import CliRunner

    from cloudlens.cli import app

    with patch("cloudlens.ingest.cur.ingest") as from_cur, \
         patch("cloudlens.ingest.costexplorer.ingest") as ce:
        ce.return_value = type(
            "Ingested",
            (),
            {"schema": None, "row_count": 0, "billing_periods": [],
             "requests": 0, "api_cost": 0.0},
        )()
        CliRunner().invoke(app, [command, "--profile", "x"])

    assert not from_cur.called, f"{command} tried to read a CUR that isn't there"
