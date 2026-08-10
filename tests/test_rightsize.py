"""Instances larger than the work they do — and the ones that only look it.

EC2 BoxUsage was the largest unexamined category on every account tested, and
the reason it stayed unexamined is that the obvious rule is dangerous. Real
average CPU across those accounts runs 0.1%-3.2%, which reads as "everything
is oversized". The peaks say otherwise: 61.7%, 69.2%, 67.4%.

A rule built on averages would have halved a database peaking at 67%. These
tests exist to keep that from being reintroduced.
"""

from __future__ import annotations

import pytest

from cloudlens.analyze import rightsize
from cloudlens.analyze.rightsize import Oversized, one_step_down
from cloudlens.store import Store


@pytest.fixture
def store():
    """ticketkore's real line: one t2.large, $74.98 over one month."""
    with Store() as s:
        s.sql("""
            CREATE TABLE cur_lines AS SELECT * FROM (VALUES
                ('Amazon Elastic Compute Cloud', 'USE2-BoxUsage:t2.large',
                 'us-east-2', 730.0, 74.98)
            ) AS t(product_code, usage_type, region, usage_amount,
                   net_amortized_cost)
        """)
        yield s


def _idle_webserver():
    return Oversized(
        instance="i-1", name="Maadima Webserver", instance_type="t2.large",
        smaller_type="t2.medium", region="us-east-2",
        peak_cpu=3.9, average_cpu=0.1,
    )


def test_halving_the_size_halves_the_price(store):
    """Sizes within a family are priced linearly, so no price list is needed."""
    found = rightsize.analyse(store, [_idle_webserver()], months=1)
    assert len(found) == 1
    assert float(found[0].monthly_saving) == pytest.approx(74.98 / 2, abs=0.01)


def test_a_busy_instance_with_a_near_zero_average_is_left_alone():
    """planorama-live: 3.2% average, 69.2% peak. Halving it starves it."""
    import datetime as dt
    from unittest.mock import MagicMock

    cw = MagicMock()
    cw.get_metric_statistics.return_value = {
        "Datapoints": [{"Average": 3.2, "Maximum": 69.2}]
    }
    end = dt.datetime.now(dt.timezone.utc)
    assert rightsize._consider(
        cw, {"InstanceId": "i-2", "InstanceType": "t3.large", "Tags": []},
        "ap-south-1", end - dt.timedelta(days=30), end,
    ) is None


def test_an_instance_we_cannot_see_is_not_resized():
    """No datapoints is not evidence of idleness."""
    import datetime as dt
    from unittest.mock import MagicMock

    cw = MagicMock()
    cw.get_metric_statistics.return_value = {"Datapoints": []}
    end = dt.datetime.now(dt.timezone.utc)
    assert rightsize._consider(
        cw, {"InstanceId": "i-3", "InstanceType": "m5.4xlarge", "Tags": []},
        "us-east-1", end - dt.timedelta(days=30), end,
    ) is None


def test_the_smallest_size_in_a_family_has_nowhere_to_go():
    assert one_step_down("t3.nano") is None
    assert one_step_down("t3.micro") == "t3.nano"
    assert one_step_down("c5a.2xlarge") == "c5a.xlarge"
    assert one_step_down("weird-type") is None


def test_instances_sharing_a_type_split_the_line(store):
    """Two t2.large on one bill line; each may claim half of half."""
    two = [_idle_webserver(),
           Oversized(instance="i-9", name="other", instance_type="t2.large",
                     smaller_type="t2.medium", region="us-east-2",
                     peak_cpu=1.0, average_cpu=0.1)]
    found = rightsize.analyse(store, two, months=1)
    assert sum(float(f.monthly_saving) for f in found) == pytest.approx(
        74.98 / 2, abs=0.01
    )


def test_it_warns_about_burstable_credits(store):
    """A smaller T instance also accrues CPU credits more slowly, so the
    ceiling falls further than the size alone suggests."""
    found = rightsize.analyse(store, [_idle_webserver()], months=1)
    assert "credits" in found[0].failure_statement
