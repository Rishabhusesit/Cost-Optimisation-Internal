"""Checking a credential before trusting a report built with it.

The tool degrades quietly. A missing permission makes one analyser return
nothing, which is indistinguishable from that analyser finding nothing — so a
report built on half the checks looks exactly like a clean account. That is
the failure mode that matters when somebody else runs this on an account we
have never seen.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

from cloudlens.collect import permissions


def _session(denied: set[str]):
    """A session where the named services raise AccessDenied."""
    def client(name, **kwargs):
        service = MagicMock()
        if name in denied:
            error = ClientError(
                {"Error": {"Code": "AccessDeniedException"}}, "op"
            )
            service.configure_mock(**{
                m: MagicMock(side_effect=error) for m in (
                    "get_cost_and_usage",
                    "get_savings_plans_purchase_recommendation",
                    "list_metrics", "get_metric_statistics", "describe_alarms",
                    "describe_instances", "describe_nat_gateways",
                    "describe_load_balancers", "describe_db_instances",
                    "describe_repositories", "get_free_tier_usage",
                )
            })
        return service

    session = MagicMock()
    session.client.side_effect = client
    return session


def test_a_full_credential_passes_everything():
    with patch("boto3.Session", return_value=_session(set())):
        results = permissions.run()
    assert all(r.granted for r in results)
    assert not any(r.blocking for r in results)


def test_losing_the_bill_is_blocking():
    """Without Cost Explorer there is nothing to analyse at all."""
    with patch("boto3.Session", return_value=_session({"ce"})):
        results = permissions.run()

    blocked = [r for r in results if r.blocking]
    assert any(r.check.action == "ce:GetCostAndUsage" for r in blocked)


def test_losing_a_resource_probe_is_not_blocking():
    """A shorter report is still a correct one; a missing bill is not."""
    with patch("boto3.Session", return_value=_session({"ecr", "rds"})):
        results = permissions.run()

    missing = {r.check.action for r in results if not r.granted}
    assert "ecr:DescribeRepositories" in missing
    assert not any(r.blocking for r in results)


def test_an_empty_account_is_a_grant_not_a_denial():
    """No repositories is an answer. It must not read as no permission."""
    session = MagicMock()
    service = MagicMock()
    service.describe_repositories.side_effect = ClientError(
        {"Error": {"Code": "ValidationException"}}, "op"
    )
    session.client.return_value = service

    with patch("boto3.Session", return_value=session):
        results = permissions.run()

    ecr = next(r for r in results
               if r.check.action == "ecr:DescribeRepositories")
    assert ecr.granted


def test_every_check_says_what_it_buys():
    """A permission list nobody can act on is just a list."""
    for check in permissions.CHECKS:
        assert check.unlocks and not check.unlocks.endswith(".")
        assert check.importance in (permissions.REQUIRED, permissions.OPTIONAL)


def test_no_credentials_at_all_reports_every_check_as_missing():
    with patch("boto3.Session", side_effect=Exception("no credentials")):
        results = permissions.run()
    assert results and not any(r.granted for r in results)


def test_no_credentials_is_not_mistaken_for_permission():
    """The first thing a new user gets wrong, and it used to read as a pass.

    botocore raises NoCredentialsError with no error code, and treating a
    missing code as "permitted but no data" told someone who had never run
    `aws configure` that every permission was granted.
    """
    from botocore.exceptions import NoCredentialsError

    session = MagicMock()
    service = MagicMock()
    for method in ("get_cost_and_usage", "list_metrics", "get_metric_statistics",
                   "describe_alarms", "describe_instances", "describe_repositories",
                   "describe_nat_gateways", "describe_load_balancers",
                   "describe_db_instances", "get_free_tier_usage",
                   "get_savings_plans_purchase_recommendation"):
        setattr(service, method, MagicMock(side_effect=NoCredentialsError()))
    session.client.return_value = service

    with patch("boto3.Session", return_value=session):
        results = permissions.run()

    assert results
    assert not any(r.granted for r in results)
    assert any(r.blocking for r in results)


def test_an_unrecognised_failure_is_not_read_as_a_grant():
    """Only two codes mean 'permitted but empty'. Everything else is unknown,
    and unknown must not be reported as yes."""
    session = MagicMock()
    service = MagicMock()
    service.describe_repositories.side_effect = ClientError(
        {"Error": {"Code": "ThrottlingException"}}, "op"
    )
    session.client.return_value = service

    with patch("boto3.Session", return_value=session):
        results = permissions.run()

    ecr = next(r for r in results if r.check.action == "ecr:DescribeRepositories")
    assert not ecr.granted
