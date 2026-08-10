"""Savings Plan savings, taken from AWS rather than invented.

A competing report on the same account exposed both halves of the bug this
replaces. The old rule took 20% of EC2 BoxUsage, so it found nothing on an
account running almost everything on Fargate — and 20% was wrong anyway: AWS
puts the one-year saving on that account at 13.1%.

Overstating by half is the specific failure this product exists not to commit.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from cloudlens.analyze import commitments


def _client(by_term):
    def respond(**kwargs):
        summary = by_term.get(kwargs["TermInYears"])
        if summary is None:
            raise RuntimeError("no recommendation")
        return {
            "SavingsPlansPurchaseRecommendation": {
                "SavingsPlansPurchaseRecommendationSummary": summary
            }
        }

    client = MagicMock()
    client.get_savings_plans_purchase_recommendation.side_effect = respond
    session = MagicMock()
    session.client.return_value = client
    return session


REAL = {
    "ONE_YEAR": {
        "HourlyCommitmentToPurchase": "0.305",
        "EstimatedMonthlySavingsAmount": "43.0882472990",
        "EstimatedSavingsPercentage": "13.0794515400",
    },
    "THREE_YEARS": {
        "HourlyCommitmentToPurchase": "0.213",
        "EstimatedMonthlySavingsAmount": "113.3419971540",
        "EstimatedSavingsPercentage": "34.4050002500",
    },
}


def test_the_number_is_awss_own():
    with patch("boto3.Session", return_value=_client(REAL)):
        found = commitments.analyse(commitments.fetch(profile="adnan"))

    assert len(found) == 1
    assert found[0].monthly_saving == pytest.approx(43.09, abs=0.01)


def test_one_year_is_the_headline_not_three():
    """Three years saves 2.6x more here. Quoting it as the headline would be
    selling: it is triple the lock-in on an account nobody can forecast."""
    with patch("boto3.Session", return_value=_client(REAL)):
        found = commitments.analyse(commitments.fetch())

    assert found[0].detail["term"] == "ONE_YEAR"
    assert any("Three years would save" in e for e in found[0].evidence)


def test_the_longer_term_is_still_reported():
    with patch("boto3.Session", return_value=_client(REAL)):
        found = commitments.analyse(commitments.fetch())

    assert any("113.34" in e for e in found[0].evidence)


def test_no_permission_produces_no_finding_rather_than_a_guess():
    """The predecessor's guess was wrong by half. Silence beats that."""
    with patch("boto3.Session", side_effect=Exception("AccessDenied")):
        assert commitments.fetch() == []
        assert commitments.analyse([]) == []


def test_an_account_too_small_to_recommend_gets_nothing():
    tiny = {"ONE_YEAR": {
        "HourlyCommitmentToPurchase": "0.001",
        "EstimatedMonthlySavingsAmount": "0.10",
        "EstimatedSavingsPercentage": "2.0",
    }}
    with patch("boto3.Session", return_value=_client(tiny)):
        assert commitments.fetch() == []


def test_the_saving_is_marked_measured_because_aws_measured_it():
    with patch("boto3.Session", return_value=_client(REAL)):
        found = commitments.analyse(commitments.fetch())

    assert found[0].confidence.value == "measured"
    assert "not a percentage we applied" in " ".join(found[0].evidence)
