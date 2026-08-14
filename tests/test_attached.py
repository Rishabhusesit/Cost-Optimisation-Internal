"""Charges that die with a resource belong in its saving.

The Client VPN finding priced $148.56 of endpoint hours and ignored the public
IPv4 addresses sitting on that endpoint's own network interfaces — money that
is gone the moment the endpoint is. `coverage` meanwhile filed the same
addresses under "no rule looks at this", which was true and unhelpful: a rule
had looked at the thing that owns them.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from cloudlens.analyze.findings import Confidence, Finding, Risk, WasteClass
from cloudlens.model import attached
from cloudlens.store import Store


@pytest.fixture
def store():
    """Four months of IPv4 charges at AWS's $0.005/hour."""
    with Store() as s:
        s.sql("""
            CREATE TABLE cur_lines AS SELECT * FROM (VALUES
                ('Amazon VPC','USE1-PublicIPv4:InUseAddress','us-east-1',
                 10432.0, 52.16)
            ) AS t(product_code, usage_type, region, usage_amount,
                   net_amortized_cost)
        """)
        yield s


def _session(interfaces):
    ec2 = MagicMock()
    ec2.describe_network_interfaces.return_value = {
        "NetworkInterfaces": interfaces
    }
    session = MagicMock()
    session.client.return_value = ec2
    return session


VPN_ENI = {
    "Association": {"PublicIp": "1.2.3.4"},
    "Description": "ClientVPN Endpoint resource. EndpointId: cvpn-endpoint-0abc",
}


def test_an_address_is_priced_at_awss_hourly_rate(store):
    """$0.005/hour x 730 = $3.65 a month, per address."""
    with patch("boto3.Session", return_value=_session([VPN_ENI])):
        found = attached.find(store, "cvpn-endpoint-0abc", "us-east-1")

    assert len(found) == 1
    assert found[0].monthly_cost == pytest.approx(3.65, abs=0.01)


def test_the_rate_does_not_shrink_with_the_length_of_the_bill(store):
    """Cost and quantity are summed over the same periods, so their ratio is
    already a rate. Dividing by months again scaled every attached charge down
    by however many months the bill covered."""
    with patch("boto3.Session", return_value=_session([VPN_ENI])):
        one = attached.find(store, "cvpn-endpoint-0abc", "us-east-1", months=1)
        four = attached.find(store, "cvpn-endpoint-0abc", "us-east-1", months=4)

    assert one[0].monthly_cost == pytest.approx(four[0].monthly_cost)


def test_an_owner_named_only_in_free_text_is_still_found(store):
    """AWS writes managed interfaces' owners into the description, because the
    interface belongs to the service rather than to an instance."""
    assert "cvpn-endpoint-0abc" in attached._owners_in(VPN_ENI["Description"])


def test_a_resource_holding_nothing_gains_nothing(store):
    with patch("boto3.Session", return_value=_session([])):
        assert attached.find(store, "cvpn-endpoint-0abc", "us-east-1") == []


def _finding(rule_id, resource, saving=100.0):
    return Finding(
        id="f1", rule_id=rule_id, title="t", waste_class=WasteClass.IDLE,
        monthly_saving=saving, confidence=Confidence.MEASURED, risk=Risk.HIGH,
        evidence=["e"], fix="f", blast_radius="b", rollback="r",
        failure_statement="s", resource_id=resource, region="us-east-1",
    )


def test_only_findings_that_remove_something_gain_attached_cost(store):
    """Resizing an instance keeps its address and its volumes, so adding them
    would invent a saving that resizing does not deliver."""
    with patch("boto3.Session", return_value=_session([VPN_ENI])):
        out = attached.apply_to(
            [_finding("instance-larger-than-its-work", "cvpn-endpoint-0abc")],
            store, regions=("us-east-1",),
        )
    assert float(out[0].monthly_saving) == pytest.approx(100.0)


def test_findings_are_replaced_not_mutated(store):
    """Findings are frozen so one analyser cannot rewrite another's numbers."""
    original = _finding("idle-network-infrastructure", "cvpn-endpoint-0abc")
    with patch("boto3.Session", return_value=_session([VPN_ENI])):
        out = attached.apply_to([original], store, regions=("us-east-1",))

    assert float(original.monthly_saving) == 100.0
    assert float(out[0].monthly_saving) > 100.0
    assert "goes with it" in " ".join(out[0].evidence)
