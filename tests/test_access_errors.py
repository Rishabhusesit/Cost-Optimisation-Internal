"""A credential that cannot read the bill should produce a sentence.

Found by running seven real accounts rather than one: Cost Explorer is a
separate permission that member accounts in an organisation routinely
withhold, so one of the seven answered AccessDenied and the tool responded
with a botocore traceback. That tells a user their tool is broken, when what
is broken is their credential — and it names neither the permission nor the
way to check.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

from cloudlens.ingest.costexplorer import AccessProblem, ingest
from cloudlens.store import Store


def _raising(code: str):
    client = MagicMock()
    client.get_cost_and_usage.side_effect = ClientError(
        {"Error": {"Code": code, "Message": "no"}}, "GetCostAndUsage"
    )
    session = MagicMock()
    session.client.return_value = client
    return session


@pytest.mark.parametrize(
    "code,expected",
    [
        ("AccessDeniedException", "ce:GetCostAndUsage"),
        ("ExpiredToken", "aws sso login"),
        ("DataUnavailableException", "24 hours"),
    ],
)
def test_each_failure_names_its_remedy(code, expected):
    with Store() as store, patch("boto3.Session", return_value=_raising(code)):
        with pytest.raises(AccessProblem) as caught:
            ingest(store, profile="p")

    assert expected in str(caught.value)


def test_the_profile_is_echoed_so_the_user_can_check_who_they_are():
    with Store() as store, patch(
        "boto3.Session", return_value=_raising("AccessDeniedException")
    ):
        with pytest.raises(AccessProblem) as caught:
            ingest(store, profile="aug-nit")

    assert "--profile aug-nit" in str(caught.value)


def test_an_unrecognised_error_is_not_swallowed():
    """Only failures we can explain get reworded. The rest must surface."""
    with Store() as store, patch(
        "boto3.Session", return_value=_raising("ThrottlingException")
    ):
        with pytest.raises(ClientError):
            ingest(store, profile="p")


def test_the_mcp_tool_answers_instead_of_throwing():
    """An agent given a stack trace apologises and guesses."""
    from cloudlens.mcp import server

    @server._guarded
    def tool():
        raise AccessProblem("grant ce:GetCostAndUsage")

    payload = json.loads(tool())
    assert payload["error"] == "access"
    assert "ce:GetCostAndUsage" in payload["message"]
    assert payload["findings"] == []
