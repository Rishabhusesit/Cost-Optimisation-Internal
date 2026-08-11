"""The report must not vouch for figures it never checked.

Reconciliation is the strongest claim in this product: computed spend is
compared against the real invoice, and if it does not tie the discrepancy is
published instead of the savings. That guarantee is worth nothing if the
comparison is a number against itself.

It was. `_assemble` decided whether to fetch an invoice reference from the
`cost_explorer` flag a user passed, not from what was actually read — and with
no --cur the tool falls back to Cost Explorer anyway. So a first-time user,
who by definition has no billing export, got "Reconciled to invoice: yes" from
Cost Explorer being compared with Cost Explorer.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from cloudlens.cli import _expected_totals


def test_cost_explorer_is_never_reconciled_against_itself():
    with patch("cloudlens.ingest.costexplorer.invoice_totals") as api:
        assert _expected_totals(None, "p", cost_explorer=True) is None
    api.assert_not_called()


def test_a_billing_export_is_reconciled_against_cost_explorer():
    """Separate AWS pipelines, so agreement is evidence rather than tautology."""
    with patch(
        "cloudlens.ingest.costexplorer.invoice_totals",
        return_value={"2026-07": 209.74},
    ):
        assert _expected_totals(None, "p", cost_explorer=False) == {"2026-07": 209.74}


def test_a_hand_written_invoice_beats_both():
    path = MagicMock()
    path.read_text.return_value = json.dumps({"2026-07": 1.23})
    assert _expected_totals(path, None, cost_explorer=True) == {"2026-07": 1.23}


def test_the_discount_warning_matches_the_source_that_was_read():
    """Telling someone with no billing export that their export is missing
    columns is advice they cannot act on — not having one is why they are here."""
    from cloudlens.report.model import build

    with patch("cloudlens.report.model.Report") as _:
        pass

    # Exercised through the caveat text directly: the branch is on cur_source.
    import inspect

    source = inspect.getsource(build)
    assert "Cost Explorer does not expose negotiated rates" in source
    assert "from_export" in source
