"""Tests for the PR integration: plan parsing, pricing, the comment."""

from __future__ import annotations

import json

import pytest

from cloudlens.analyze import engine
from cloudlens.ci import comment, price
from cloudlens.ci import plan as ci_plan
from cloudlens.fixtures import repo as repo_fixture
from cloudlens.fixtures import synth
from cloudlens.ingest import cur
from cloudlens.model import inventory, provenance, ratecard
from cloudlens.store import Store


@pytest.fixture(scope="session")
def estate(tmp_path_factory):
    root = tmp_path_factory.mktemp("ci-estate")
    cur_path, _ = synth.generate(root / "cur")
    repo_path = repo_fixture.generate(root / "repo")
    plan_path = repo_fixture.write_plan(repo_path)
    return cur_path, repo_path, plan_path


@pytest.fixture
def priced(estate):
    cur_path, repo_path, plan_path = estate
    with Store() as store:
        ingested = cur.ingest(store, str(cur_path))
        coverage = provenance.attribute(
            inventory.build(store, ingested.schema), repo_root=repo_path
        )
        findings = engine.run(
            store, attributions=coverage.attributions,
            months=len(ingested.billing_periods),
        )
        parsed = ci_plan.locate(ci_plan.parse(plan_path), repo_path)
        yield (
            parsed,
            price.estimate(parsed.priced_changes, ratecard.derive(store)),
            findings,
            ratecard.effective_discount(store),
        )


# --- plan parsing -----------------------------------------------------


def test_plan_is_parsed(estate):
    _, _, plan_path = estate
    parsed = ci_plan.parse(plan_path)

    assert parsed.terraform_version == "1.9.5"
    actions = {c.address: c.action for c in parsed.changes}
    assert actions["aws_ebs_volume.orders_data"] == "create"
    assert actions["aws_nat_gateway.orders_egress"] == "delete"


def test_replace_is_recognised():
    """Terraform expresses a replace as ["delete", "create"]."""
    parsed = ci_plan.parse(
        {
            "resource_changes": [
                {
                    "address": "aws_instance.x",
                    "type": "aws_instance",
                    "name": "x",
                    "change": {
                        "actions": ["delete", "create"],
                        "before": {"instance_type": "m5.large"},
                        "after": {"instance_type": "m5.xlarge"},
                    },
                }
            ]
        }
    )
    assert parsed.changes[0].action == "replace"


def test_no_op_changes_are_ignored():
    parsed = ci_plan.parse(
        {
            "resource_changes": [
                {
                    "address": "aws_instance.x",
                    "type": "aws_instance",
                    "name": "x",
                    "change": {"actions": ["no-op"], "before": {}, "after": {}},
                }
            ]
        }
    )
    assert parsed.changes == []


def test_state_json_is_refused_with_a_useful_message(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"values": {"root_module": {}}}))
    with pytest.raises(ValueError, match="no `resource_changes`"):
        ci_plan.parse(path)


def test_unparseable_input_says_how_to_generate_a_plan(tmp_path):
    path = tmp_path / "junk.json"
    path.write_text("not json at all")
    with pytest.raises(ValueError, match="terraform show -json"):
        ci_plan.parse(path)


def test_changes_are_located_in_source(estate):
    """The plan carries no file or line; without them a comment is not actionable."""
    _, repo_path, plan_path = estate
    parsed = ci_plan.locate(ci_plan.parse(plan_path), repo_path)

    volume = next(c for c in parsed.changes if c.name == "orders_data")
    assert volume.code_path == "infra/orders/main.tf"
    assert volume.code_line > 0
    assert "infra/orders/main.tf" in parsed.touched_files


# --- pricing ----------------------------------------------------------


def test_creation_is_priced_at_the_effective_rate(priced):
    _, estimate, _, discount = priced
    volume = next(
        e for e in estimate.estimates if e.change.name == "orders_data"
    )
    # 500 GB at the account's gp2 rate, which is 16% below public pricing.
    assert volume.pricing is price.Pricing.MEASURED
    assert volume.monthly_delta == pytest.approx(500 * 0.10 * (1 - discount), abs=0.01)


def test_update_prices_the_difference_not_the_end_state(priced):
    """Pricing `after` alone would report a tag edit as a huge increase."""
    _, estimate, _, _ = priced
    resize = next(e for e in estimate.estimates if e.change.name == "orders_worker")

    c5 = 0.21 * price.HOURS_PER_MONTH
    m5 = 0.16128 * price.HOURS_PER_MONTH
    assert resize.monthly_delta == pytest.approx(c5 - m5, abs=0.01)
    assert resize.monthly_delta < c5  # not the full end-state cost


def test_no_change_to_priced_attributes_is_zero():
    from cloudlens.model.ratecard import Rate, RateCard, RateConfidence

    card = RateCard(
        rates=[
            Rate("AmazonEC2", "BoxUsage:m5.xlarge", "us-east-1", "m5.xlarge", None,
                 0.16, 720, 115.2, 30, RateConfidence.MEASURED)
        ],
        billing_periods=["2026-07"],
    )
    parsed = ci_plan.parse(
        {
            "resource_changes": [
                {
                    "address": "aws_instance.x",
                    "type": "aws_instance",
                    "name": "x",
                    "change": {
                        "actions": ["update"],
                        "before": {"instance_type": "m5.xlarge", "tags": {"a": "1"}},
                        "after": {"instance_type": "m5.xlarge", "tags": {"a": "2"}},
                    },
                }
            ]
        }
    )
    estimate = price.estimate(parsed.priced_changes, card)
    assert estimate.monthly_delta == pytest.approx(0.0, abs=0.005)
    assert "No change to the priced attributes" in estimate.estimates[0].note


def test_deletion_is_a_saving(priced):
    _, estimate, _, _ = priced
    nat = next(e for e in estimate.estimates if e.change.name == "orders_egress")
    assert nat.monthly_delta < 0


def test_unknown_usage_type_is_unpriced_not_guessed(priced):
    """The core discipline: an honest gap beats a confident wrong number."""
    _, estimate, _, _ = priced
    gpu = next(e for e in estimate.estimates if e.change.name == "gpu_trainer")

    assert gpu.pricing is price.Pricing.UNPRICED
    assert gpu.monthly_delta == 0.0
    assert "decline to substitute public pricing" in gpu.note


def test_unsupported_resource_types_are_declared(priced):
    _, estimate, _, _ = priced
    sg = next(e for e in estimate.estimates if e.change.resource_type == "aws_security_group")
    assert sg.pricing is price.Pricing.UNSUPPORTED


def test_headline_excludes_what_we_could_not_price(priced):
    _, estimate, _, _ = priced
    assert estimate.has_gaps
    assert estimate.monthly_delta == pytest.approx(
        sum(e.monthly_delta for e in estimate.priced)
    )


def test_regional_usage_type_prefixes_still_match():
    """Outside us-east-1 the CUR prefixes usage types, e.g. EUW1-BoxUsage:..."""
    from cloudlens.model.ratecard import Rate, RateCard, RateConfidence

    card = RateCard(
        rates=[
            Rate("AmazonEC2", "EUW1-BoxUsage:m5.large", "eu-west-1", "m5.large",
                 None, 0.10, 720, 72.0, 30, RateConfidence.MEASURED)
        ],
        billing_periods=["2026-07"],
    )
    parsed = ci_plan.parse(
        {
            "resource_changes": [
                {
                    "address": "aws_instance.x",
                    "type": "aws_instance",
                    "name": "x",
                    "change": {
                        "actions": ["create"],
                        "before": None,
                        "after": {"instance_type": "m5.large"},
                    },
                }
            ]
        }
    )
    estimate = price.estimate(parsed.priced_changes, card)
    assert estimate.estimates[0].pricing is price.Pricing.MEASURED


# --- the callback -----------------------------------------------------


def test_related_findings_are_surfaced(priced):
    """The differentiated half: what you already left running from this code."""
    parsed, _, findings, _ = priced
    related = comment.related_findings(findings, parsed.touched_files)

    assert related
    assert all(f.code_path for f in related)
    assert any(f.rule_id == "gp2-to-gp3" for f in related)
    assert related == sorted(related, key=lambda f: f.monthly_saving, reverse=True)


def test_unrelated_findings_are_not_surfaced(priced):
    parsed, _, findings, _ = priced
    related = comment.related_findings(findings, {"unrelated/elsewhere.tf"})
    assert related == []


def test_findings_without_a_code_path_are_skipped(priced):
    _, _, findings, _ = priced
    unowned = [f for f in findings if not f.code_path]
    assert unowned, "expected at least one click-ops finding in the fixture"

    related = comment.related_findings(findings, {"infra/orders/main.tf"})
    assert all(f.code_path for f in related)


# --- the comment ------------------------------------------------------


def test_comment_states_the_delta_and_the_discount(priced):
    parsed, estimate, findings, discount = priced
    body = comment.render(
        estimate,
        comment.related_findings(findings, parsed.touched_files),
        discount=discount,
        reconciled=True,
    )

    assert "This change adds" in body
    assert "negotiated rates" in body
    assert "16.0% below public pricing" in body
    assert comment.MARKER in body  # so CI can find and update its own comment


def test_comment_warns_when_rates_are_unreconciled(priced):
    _, estimate, _, _ = priced
    body = comment.render(estimate, [], reconciled=False)
    assert "provisional" in body


def test_comment_discloses_what_it_could_not_price(priced):
    _, estimate, _, _ = priced
    body = comment.render(estimate, [], reconciled=True)
    assert "Not priced" in body
    assert "p4d.24xlarge" in body


def test_comment_includes_the_callback(priced):
    parsed, estimate, findings, _ = priced
    body = comment.render(
        estimate, comment.related_findings(findings, parsed.touched_files),
        reconciled=True,
    )
    assert "Already running from this code" in body
    assert "better placed to fix these" in body


# --- the gate ---------------------------------------------------------


def test_no_threshold_means_no_gate(priced):
    _, estimate, _, _ = priced
    verdict = comment.decide(estimate)
    assert verdict.passed
    assert "No cost threshold" in verdict.reason


def test_gate_fails_above_the_threshold(priced):
    _, estimate, _, _ = priced
    verdict = comment.decide(estimate, max_monthly_increase=10.0)
    assert not verdict.passed
    assert "above the" in verdict.reason


def test_gate_passes_within_the_threshold(priced):
    _, estimate, _, _ = priced
    verdict = comment.decide(estimate, max_monthly_increase=10_000.0)
    assert verdict.passed
