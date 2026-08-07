"""Where the reconciliation gate gets the invoice figure.

The gate is the strongest claim in the product and it never ran, because it
required a hand-written invoices.json and nobody writes one. Asking AWS
directly is what turns it from a feature into something that happens.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from cloudlens.cli import _expected_totals
from cloudlens.ingest import costexplorer


def _client(results):
    client = MagicMock()
    client.get_cost_and_usage.return_value = {"ResultsByTime": results}
    session = MagicMock()
    session.client.return_value = client
    return session


def test_totals_are_keyed_by_billing_period():
    session = _client([
        {"TimePeriod": {"Start": "2026-07-01"},
         "Total": {"UnblendedCost": {"Amount": "209.74"}}},
        {"TimePeriod": {"Start": "2026-08-01"},
         "Total": {"UnblendedCost": {"Amount": "40.89"}}},
    ])
    with patch("boto3.Session", return_value=session):
        assert costexplorer.invoice_totals() == {"2026-07": 209.74, "2026-08": 40.89}


def test_no_permission_yields_no_reference_rather_than_a_guess():
    # NO_REFERENCE is honest. Inventing a total would make the gate pass by
    # construction, which is worse than not running it.
    with patch("boto3.Session", side_effect=Exception("AccessDenied")):
        assert costexplorer.invoice_totals() == {}


def test_a_hand_written_file_wins():
    """Whoever typed the number off a PDF has the invoice; we have an API."""
    path = MagicMock()
    path.read_text.return_value = json.dumps({"2026-07": 1.23})

    with patch.object(costexplorer, "invoice_totals") as api:
        assert _expected_totals(path, None) == {"2026-07": 1.23}
    api.assert_not_called()


def test_aws_is_asked_when_no_file_is_given():
    with patch(
        "cloudlens.ingest.costexplorer.invoice_totals",
        return_value={"2026-07": 209.74},
    ):
        assert _expected_totals(None, "p") == {"2026-07": 209.74}


def test_cost_explorer_is_not_reconciled_against_itself():
    """Agreement between a number and itself is not evidence of anything."""
    with patch("cloudlens.ingest.costexplorer.invoice_totals") as api:
        assert _expected_totals(None, "p", cost_explorer=True) is None
    api.assert_not_called()
