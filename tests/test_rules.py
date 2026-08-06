"""Tests for the rule engine and the shipped rules.

The fixture plants each finding with a known dollar value, so these tests are a
benchmark as well as a regression suite: they check we find the waste, and that
we price it correctly at the customer's negotiated rate.
"""

from __future__ import annotations

import pytest

from cloudlens.analyze import engine
from cloudlens.analyze.findings import Confidence, Risk, WasteClass, bounds, expected_value
from cloudlens.fixtures import repo as repo_fixture
from cloudlens.fixtures import synth
from cloudlens.ingest import cur
from cloudlens.model import inventory, provenance
from cloudlens.store import Store


@pytest.fixture(scope="session")
def estate(tmp_path_factory):
    root = tmp_path_factory.mktemp("rules-estate")
    cur_path, truth = synth.generate(root / "cur")
    repo_path = repo_fixture.generate(root / "repo")
    return cur_path, repo_path, truth


@pytest.fixture
def findings(estate):
    cur_path, repo_path, truth = estate
    with Store() as store:
        ingested = cur.ingest(store, str(cur_path))
        coverage = provenance.attribute(
            inventory.build(store, ingested.schema), repo_root=repo_path
        )
        yield (
            engine.run(
                store,
                attributions=coverage.attributions,
                months=len(ingested.billing_periods),
            ),
            truth,
        )


# --- rule loading -----------------------------------------------------


def test_shipped_rules_load():
    rules = engine.load_rules()
    assert len(rules) >= 5
    assert all(rule.id for rule in rules)


def test_every_rule_carries_the_five_mandatory_fields():
    """A finding without these is unactionable, so a rule without them is invalid."""
    for rule in engine.load_rules():
        assert rule.evidence, f"{rule.id} has no evidence"
        assert rule.blast_radius, f"{rule.id} has no blast radius"
        assert rule.rollback, f"{rule.id} has no rollback"
        assert rule.failure_statement, f"{rule.id} has no failure statement"
        assert rule.fix, f"{rule.id} has no fix"


def test_every_rule_cites_a_best_practice():
    """Citing AWS's own published guidance is what makes a finding unarguable."""
    for rule in engine.load_rules():
        assert rule.lens, f"{rule.id} cites no lens"
        assert rule.best_practice, f"{rule.id} cites no best practice"


def test_missing_required_field_is_refused(tmp_path):
    (tmp_path / "bad.toml").write_text(
        '[[rule]]\nid = "x"\ntitle = "y"\nwaste_class = "idle"\ndetect = "SELECT 1"\n'
    )
    with pytest.raises(ValueError, match="missing required field"):
        engine.load_rules(tmp_path)


def test_duplicate_rule_ids_are_refused(tmp_path):
    body = (
        'id = "dupe"\ntitle = "t"\nwaste_class = "idle"\ndetect = "SELECT 1 AS saving"\n'
        'fix = "f"\nblast_radius = "b"\nrollback = "r"\nfailure_statement = "s"\n'
    )
    (tmp_path / "a.toml").write_text(f"[[rule]]\n{body}")
    (tmp_path / "b.toml").write_text(f"[[rule]]\n{body}")
    with pytest.raises(ValueError, match="Duplicate rule id"):
        engine.load_rules(tmp_path)


def test_rule_without_a_saving_column_is_refused(tmp_path):
    (tmp_path / "r.toml").write_text(
        '[[rule]]\nid = "x"\ntitle = "t"\nwaste_class = "idle"\n'
        'detect = "SELECT 1 AS something_else"\nfix = "f"\nblast_radius = "b"\n'
        'rollback = "r"\nfailure_statement = "s"\n'
    )
    rules = engine.load_rules(tmp_path)
    with Store() as store, pytest.raises(ValueError, match="must select a 'saving'"):
        engine.run(store, rules=rules)


# --- the shipped rules find their planted findings --------------------


def test_every_planted_finding_is_found(findings):
    found, truth = findings
    found_ids = {f.rule_id for f in found}
    assert found_ids == set(truth.planted_findings)


def test_savings_match_the_planted_values(findings):
    """Priced at the customer's effective rate, not list price."""
    found, truth = findings
    for finding in found:
        expected = truth.planted_findings[finding.rule_id]
        assert finding.monthly_saving == pytest.approx(expected, abs=0.01), finding.rule_id


def test_savings_are_monthly_not_per_period(findings):
    """A two-month CUR must not report double the monthly saving."""
    found, truth = findings
    eip = next(f for f in found if f.rule_id == "idle-elastic-ip")
    # Two periods at 3.60 gross each; the monthly figure is one period's worth.
    assert eip.monthly_saving == pytest.approx(3.60 * (1 - synth.EDP_DISCOUNT), abs=0.01)
    assert eip.annual_saving == pytest.approx(eip.monthly_saving * 12)


def test_idle_nat_gateway_needs_both_hours_and_no_bytes(findings):
    found, _ = findings
    nat = next(f for f in found if f.rule_id == "idle-nat-gateway")
    assert nat.detail["hours"] > 0
    assert nat.detail["gb_processed"] < 1.0
    assert nat.risk is Risk.MEDIUM  # deleting a gateway can break egress


def test_evidence_is_rendered_with_real_numbers(findings):
    found, _ = findings
    eip = next(f for f in found if f.rule_id == "idle-elastic-ip")
    assert any("idle-address hours" in item for item in eip.evidence)
    assert "{" not in " ".join(eip.evidence), "a template placeholder was left unrendered"


def test_findings_inherit_ownership_from_the_ladder(findings):
    """A finding nobody owns cannot be actioned, so ownership rides along."""
    found, _ = findings
    gp2 = next(f for f in found if f.rule_id == "gp2-to-gp3")
    assert gp2.team == "@payments-platform"
    assert gp2.code_path == "infra/orders/main.tf"
    assert gp2.location.startswith("infra/orders/main.tf:")


def test_findings_cite_their_best_practice(findings):
    found, _ = findings
    assert all(f.citation for f in found)
    eip = next(f for f in found if f.rule_id == "idle-elastic-ip")
    assert eip.citation == "AWS Well-Architected Framework COST04-BP02"


# --- confidence and ranking -------------------------------------------


def test_s3_lifecycle_saving_is_bounded_not_measured(findings):
    """Object age is invisible in the CUR, so the size is a bound."""
    found, _ = findings
    s3 = next(f for f in found if f.rule_id == "s3-no-lifecycle")
    assert s3.confidence is Confidence.BOUNDED
    assert any("bound" in item.lower() for item in s3.evidence)


def test_gp2_saving_is_derived_from_a_published_ratio(findings):
    found, _ = findings
    gp2 = next(f for f in found if f.rule_id == "gp2-to-gp3")
    assert gp2.confidence is Confidence.DERIVED


def test_expected_value_is_below_the_optimistic_sum(findings):
    """Never quote the ceiling as if it were a forecast."""
    found, _ = findings
    pessimistic, optimistic = bounds(found)
    expected = expected_value(found)

    assert pessimistic < expected < optimistic
    assert optimistic == pytest.approx(sum(f.monthly_saving for f in found))


def test_ranking_prefers_certain_low_risk_savings(findings):
    found, _ = findings
    assert [f.priority for f in found] == sorted(
        (f.priority for f in found), reverse=True
    )

    # Cross-AZ is the largest saving and leads despite carrying medium risk.
    assert found[0].rule_id == "cross-az-transfer"


def test_trivial_findings_are_dropped(estate):
    """A long tail of pennies buries the things that matter."""
    cur_path, _, _ = estate
    with Store() as store:
        ingested = cur.ingest(store, str(cur_path))
        generous = engine.run(store, months=len(ingested.billing_periods), min_saving=0.0)
        strict = engine.run(store, months=len(ingested.billing_periods), min_saving=10.0)

    assert len(strict) < len(generous)
    assert all(f.monthly_saving >= 10.0 for f in strict)


def test_overly_broad_rule_is_refused(tmp_path):
    """A rule matching everything is a bug, not a jackpot."""
    (tmp_path / "broad.toml").write_text(
        '[[rule]]\nid = "everything"\ntitle = "t"\nwaste_class = "idle"\n'
        'detect = """SELECT i AS resource_id, 1.0 AS saving '
        'FROM range(1000) t(i)"""\n'
        'fix = "f"\nblast_radius = "b"\nrollback = "r"\nfailure_statement = "s"\n'
    )
    rules = engine.load_rules(tmp_path)
    with Store() as store, pytest.raises(ValueError, match="above the"):
        engine.run(store, rules=rules)


def test_waste_classes_are_spread_across_the_taxonomy(findings):
    found, _ = findings
    classes = {f.waste_class for f in found}
    assert WasteClass.ARCHITECTURE in classes
    assert WasteClass.LIFECYCLE in classes
    assert WasteClass.ORPHANED in classes


# --- coverage: what we did not examine --------------------------------


def test_coverage_splits_every_dollar(estate):
    """A report with three findings looks the same whether it examined 95% of
    the bill or 5%. Coverage is what makes that visible."""
    from cloudlens.analyze import coverage as cov

    cur_path, _, _ = estate
    with Store() as store:
        ingested = cur.ingest(store, str(cur_path))
        findings = engine.run(store, months=len(ingested.billing_periods))
        result = cov.analyse(store, findings, months=len(ingested.billing_periods))

    assert result.total > 0
    assert result.with_findings + result.clean + result.unexamined == pytest.approx(
        result.total
    )


def test_unexamined_spend_is_reported(estate):
    """Services no rule looks at must be named, not silently omitted."""
    from cloudlens.analyze import coverage as cov

    cur_path, _, _ = estate
    with Store() as store:
        ingested = cur.ingest(store, str(cur_path))
        findings = engine.run(store, months=len(ingested.billing_periods))
        result = cov.analyse(store, findings, months=len(ingested.billing_periods))

    assert result.unexamined > 0, "the fixture has spend no rule covers"
    assert result.blind_spots
    assert result.blind_spots == sorted(
        result.blind_spots, key=lambda s: s.monthly_cost, reverse=True
    )


def test_flagged_usage_types_are_attributed_to_a_finding(estate):
    from cloudlens.analyze import coverage as cov

    cur_path, _, _ = estate
    with Store() as store:
        ingested = cur.ingest(store, str(cur_path))
        findings = engine.run(store, months=len(ingested.billing_periods))
        result = cov.analyse(store, findings, months=len(ingested.billing_periods))

    flagged = [s for s in result.segments if s.status == "finding"]
    assert flagged, "rules fired, so some segment must be marked as a finding"
    assert all(s.rules for s in flagged)


def test_null_resource_ids_do_not_inflate_coverage(tmp_path):
    """Cost Explorer has no resource ids at all. An earlier implementation
    joined on them and reported 100% coverage on every account."""
    import duckdb

    from cloudlens.analyze import coverage as cov

    path = tmp_path / "no-ids.parquet"
    con = duckdb.connect()
    con.execute(
        f"""
        COPY (SELECT
            '2026-07-01T00:00:00Z' AS "bill_billing_period_start_date",
            'Usage' AS "line_item_line_item_type",
            'AmazonSomethingExotic' AS "line_item_product_code",
            'USE1-NobodyHasARuleForThis' AS "line_item_usage_type",
            100.0 AS "line_item_usage_amount",
            50.0 AS "line_item_unblended_cost"
        ) TO '{path}' (FORMAT PARQUET)
        """
    )
    con.close()

    with Store() as store:
        cur.ingest(store, str(path))
        result = cov.analyse(store, [], months=1)

    assert result.unexamined == pytest.approx(50.0)
    assert result.examined_fraction == 0.0
