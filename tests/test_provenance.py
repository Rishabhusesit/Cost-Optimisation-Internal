"""Tests for inventory, the code join, and the provenance ladder."""

from __future__ import annotations

import pytest

from cloudlens.code import git, terraform
from cloudlens.fixtures import repo as repo_fixture
from cloudlens.fixtures import synth
from cloudlens.ingest import cur
from cloudlens.model import inventory, provenance
from cloudlens.model.provenance import Rung
from cloudlens.schema import Dialect
from cloudlens.store import Store


@pytest.fixture(scope="session")
def estate(tmp_path_factory):
    """A CUR and a matching repo, generated once."""
    root = tmp_path_factory.mktemp("estate")
    cur_path, truth = synth.generate(root / "cur", dialect=Dialect.V2)
    repo_path = repo_fixture.generate(root / "repo")
    return cur_path, repo_path, truth


@pytest.fixture
def coverage(estate):
    cur_path, repo_path, _ = estate
    with Store() as store:
        ingested = cur.ingest(store, str(cur_path))
        resources = inventory.build(store, ingested.schema)
        yield provenance.attribute(
            resources,
            repo_root=repo_path,
            unallocated_pool=inventory.unattributed_spend(store),
        )


# --- inventory --------------------------------------------------------


def test_inventory_is_built_from_the_bill_alone(estate):
    """A resource on the bill is real, whatever the inventory APIs say."""
    cur_path, _, _ = estate
    with Store() as store:
        ingested = cur.ingest(store, str(cur_path))
        resources = inventory.build(store, ingested.schema)

    ids = {r.resource_id for r in resources}
    assert ids == {
        "i-0aaa1111",
        "i-0bbb2222",
        "db-prod-1",
        "arn:aws:s3:::example-bucket",
        "vol-0gp2legacy",
        "nat-0idle99",
        "nat-0shaped1",
        "i-0uatworker",
        "eipalloc-0idle01",
    }


def test_first_seen_is_a_creation_time_proxy(estate):
    cur_path, _, _ = estate
    with Store() as store:
        ingested = cur.ingest(store, str(cur_path))
        resources = {r.resource_id: r for r in inventory.build(store, ingested.schema)}

    ec2 = resources["i-0aaa1111"]
    assert ec2.first_seen is not None and ec2.last_seen is not None
    assert ec2.first_seen < ec2.last_seen


def test_aws_generated_tags_survive_ingest(estate):
    """Rung 3 needs no API access — the CUR already carries the tags."""
    cur_path, _, _ = estate
    with Store() as store:
        ingested = cur.ingest(store, str(cur_path))
        resources = {r.resource_id: r for r in inventory.build(store, ingested.schema)}

    assert resources["i-0bbb2222"].aws_tags == {
        "aws:autoscaling-group-name": "legacy-batch"
    }
    assert resources["i-0aaa1111"].tags == {}


def test_line_items_without_a_resource_id_become_an_unallocated_pool(estate):
    """Fees, tax and per-request charges carry no resource id. Never split by guess."""
    cur_path, _, _ = estate
    with Store() as store:
        cur.ingest(store, str(cur_path))
        pool = inventory.unattributed_spend(store)
    assert pool > 0


# --- terraform code join ----------------------------------------------


def test_state_maps_resource_ids_to_addresses(estate):
    _, repo_path, _ = estate
    index = terraform.build_index(repo_path)

    hit = index.lookup("i-0aaa1111")
    assert hit is not None
    state, declaration = hit
    assert state.address == "aws_instance.orders_worker"
    assert declaration is not None


def test_declaration_line_number_is_exact(estate):
    """An off-by-one here makes every finding point at the wrong line."""
    _, repo_path, _ = estate
    index = terraform.build_index(repo_path)

    _, declaration = index.lookup("i-0aaa1111")
    source = declaration.file.read_text().splitlines()
    assert source[declaration.line - 1].lstrip().startswith('resource "aws_instance"')


def test_arn_and_bare_id_both_resolve(estate):
    _, repo_path, _ = estate
    index = terraform.build_index(repo_path)

    assert index.lookup("i-0aaa1111") is not None
    assert (
        index.lookup("arn:aws:ec2:us-east-1:444455556666:instance/i-0aaa1111")
        is not None
    )


def test_data_sources_are_not_treated_as_resources(estate):
    """A data block is a lookup, not a billable resource."""
    _, repo_path, _ = estate
    index = terraform.build_index(repo_path)
    assert index.lookup("ami-0abc123") is None


def test_codeowners_maps_paths_to_teams(estate):
    _, repo_path, _ = estate
    owners = git.load_codeowners(repo_path)

    assert owners.owners_for("infra/orders/main.tf") == ["@payments-platform"]
    assert owners.owners_for("infra/data/main.tf") == ["@data-engineering"]
    assert owners.owners_for("README.md") == []


def test_git_blame_identifies_the_author(estate):
    _, repo_path, _ = estate
    index = terraform.build_index(repo_path)
    _, declaration = index.lookup("i-0aaa1111")

    authorship = git.blame(repo_path, declaration.file, declaration.line)
    assert authorship is not None
    assert authorship.author == "Priya Raman"
    assert authorship.email == "priya@example.com"
    assert authorship.commit and len(authorship.commit) == 12


# --- the ladder -------------------------------------------------------


def test_code_beats_tags(coverage):
    """Rung 1 is stronger and more durable than any tag."""
    by_id = {a.resource.resource_id: a for a in coverage.attributions}

    ec2 = by_id["i-0aaa1111"]
    assert ec2.rung is Rung.IAC
    assert ec2.team == "@payments-platform"
    assert ec2.owner == "Priya Raman"
    assert ec2.code_path == "infra/orders/main.tf"
    assert ec2.terraform_address == "aws_instance.orders_worker"


def test_click_ops_resource_falls_through_to_aws_tags(coverage):
    """Absent from code, but an AWS-generated tag still names the construct."""
    by_id = {a.resource.resource_id: a for a in coverage.attributions}

    asg_member = by_id["i-0bbb2222"]
    assert asg_member.rung is Rung.AWS_TAG
    assert asg_member.team == "legacy-batch"
    assert asg_member.code_path is None


def test_the_residual_is_reported_not_guessed(coverage):
    """Resources resolving to nothing are a finding, not a silent gap."""
    unattributed = {a.resource.resource_id for a in coverage.unattributed}
    assert unattributed == {"arn:aws:s3:::example-bucket", "eipalloc-0idle01"}
    assert all(a.rung is None for a in coverage.unattributed)


def test_coverage_is_measured_by_spend_not_resource_count(coverage):
    """Counting resources flatters the result; spend is what matters."""
    assert coverage.attributed_fraction == pytest.approx(
        coverage.attributed_cost / coverage.total_cost
    )
    # 5 of 7 resources attributed, but by spend it is a different number.
    assert coverage.attributed_fraction != 7 / 9


def test_meets_the_eighty_percent_exit_criterion(coverage):
    assert coverage.attributed_fraction > 0.80


def test_rung_breakdown_is_reported(coverage):
    """The report must say which rung produced each dollar."""
    breakdown = coverage.by_rung()
    assert set(breakdown) == {Rung.IAC, Rung.AWS_TAG}
    assert breakdown[Rung.IAC] > breakdown[Rung.AWS_TAG]
    assert sum(breakdown.values()) == pytest.approx(coverage.attributed_cost)


def test_unallocated_pool_counts_against_coverage(coverage):
    """Line items with no resource id must not be quietly excluded."""
    assert coverage.unallocated_pool > 0
    assert coverage.total_cost > sum(a.cost for a in coverage.attributions)


def test_human_question_contains_what_we_already_know(coverage):
    """Ask only what we genuinely cannot determine."""
    question = next(
        provenance.question_for(a)
        for a in coverage.unattributed
        if a.resource.resource_id == "arn:aws:s3:::example-bucket"
    )
    assert "arn:aws:s3:::example-bucket" in question
    assert "AmazonS3" in question
    assert "first billed" in question
    assert "Which team owns this" in question


def test_works_with_no_repo_at_all(estate):
    """Account-only mode still attributes via tags, and says so."""
    cur_path, _, _ = estate
    with Store() as store:
        ingested = cur.ingest(store, str(cur_path))
        resources = inventory.build(store, ingested.schema)
        coverage = provenance.attribute(resources, repo_root=None)

    assert set(coverage.by_rung()) == {Rung.AWS_TAG}
    assert coverage.attributed_fraction < 0.5  # much worse without code
