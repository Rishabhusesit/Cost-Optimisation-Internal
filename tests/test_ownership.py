"""Tests for the ownership loop: answers, rules, the tagging plan, CloudTrail."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from cloudlens.collect import cloudtrail
from cloudlens.fixtures import repo as repo_fixture
from cloudlens.fixtures import synth
from cloudlens.ingest import cur
from cloudlens.model import inventory, provenance
from cloudlens.model.provenance import Rung
from cloudlens.ownership import answers, plan
from cloudlens.store import Store


@pytest.fixture(scope="session")
def estate(tmp_path_factory):
    root = tmp_path_factory.mktemp("ownership-estate")
    cur_path, _ = synth.generate(root / "cur")
    repo_path = repo_fixture.generate(root / "repo")
    return cur_path, repo_path


@pytest.fixture
def resources(estate):
    cur_path, _ = estate
    with Store() as store:
        ingested = cur.ingest(store, str(cur_path))
        yield inventory.build(store, ingested.schema), inventory.unattributed_spend(store)


# --- the answer file --------------------------------------------------


def test_answers_round_trip(tmp_path):
    file = answers.load(tmp_path)
    file.record("i-0abc", team="@platform", answered_by="priya@example.com")
    file.save()

    reloaded = answers.load(tmp_path)
    entry, how = reloaded.resolve("i-0abc")
    assert entry.team == "@platform"
    assert entry.answered_by == "priya@example.com"
    assert entry.answered_at is not None
    assert how == "answered directly"


def test_answers_live_in_the_repo(tmp_path):
    """Version-controlled, not in a vendor database — that is the point."""
    file = answers.load(tmp_path)
    file.record("i-0abc", team="@platform")
    path = file.save()

    assert path.parent == tmp_path
    assert path.name == "cloudlens-ownership.json"


def test_file_is_written_in_stable_order(tmp_path):
    """Unstable ordering makes every run a noisy git diff."""
    first = answers.load(tmp_path)
    for resource in ("i-0ccc", "i-0aaa", "i-0bbb"):
        first.record(resource, team="@platform")
    first.save()
    original = (tmp_path / answers.FILENAME).read_text()

    second = answers.load(tmp_path)
    second.save()
    assert (tmp_path / answers.FILENAME).read_text() == original


def test_missing_file_is_not_an_error(tmp_path):
    file = answers.load(tmp_path)
    assert file.answers == {}
    assert file.resolve("anything") is None


def test_corrupt_file_fails_loudly(tmp_path):
    (tmp_path / answers.FILENAME).write_text("{not json")
    with pytest.raises(ValueError, match="not valid JSON"):
        answers.load(tmp_path)


def test_unknown_schema_version_is_refused(tmp_path):
    (tmp_path / answers.FILENAME).write_text('{"version": 99, "answers": []}')
    with pytest.raises(ValueError, match="schema version"):
        answers.load(tmp_path)


# --- rules: one answer covering many resources ------------------------


def test_glob_rule_matches_a_class_of_resources(tmp_path):
    file = answers.load(tmp_path)
    file.add_rule(answers.Rule(match="arn:aws:s3:::analytics-*", team="@data"))

    entry, how = file.resolve("arn:aws:s3:::analytics-exports")
    assert entry.team == "@data"
    assert "matched rule" in how
    assert file.resolve("arn:aws:s3:::billing-exports") is None


def test_regex_rule_is_supported(tmp_path):
    file = answers.load(tmp_path)
    file.add_rule(answers.Rule(match=r"re:^i-0[ab]{3}", team="@platform"))

    assert file.resolve("i-0aaa1111") is not None
    assert file.resolve("i-0ccc3333") is None


def test_invalid_regex_does_not_crash_the_run(tmp_path):
    file = answers.load(tmp_path)
    file.add_rule(answers.Rule(match="re:[unclosed", team="@platform"))
    assert file.resolve("anything") is None


def test_direct_answer_beats_a_rule(tmp_path):
    file = answers.load(tmp_path)
    file.add_rule(answers.Rule(match="i-*", team="@catch-all"))
    file.record("i-0abc", team="@specific")

    entry, _ = file.resolve("i-0abc")
    assert entry.team == "@specific"


# --- the ladder honours recorded answers ------------------------------


def test_recorded_answer_closes_the_question(estate, resources):
    _, repo_path = estate
    inventory_rows, pool = resources

    before = provenance.attribute(
        inventory_rows, repo_root=repo_path, unallocated_pool=pool,
        ownership=answers.OwnershipFile(path=repo_path / answers.FILENAME),
    )
    unanswered = {a.resource.resource_id for a in before.unattributed}
    assert unanswered == {"arn:aws:s3:::example-bucket", "eipalloc-0idle01"}

    file = answers.OwnershipFile(path=repo_path / answers.FILENAME)
    for resource_id in unanswered:
        file.record(resource_id, team="@data-engineering")
    after = provenance.attribute(
        inventory_rows, repo_root=repo_path, unallocated_pool=pool, ownership=file
    )

    assert after.unattributed == []
    assert after.attributed_fraction > before.attributed_fraction


def test_human_answer_outranks_inference(estate, resources):
    """A recorded answer is ground truth and must not be second-guessed."""
    _, repo_path = estate
    inventory_rows, pool = resources

    file = answers.OwnershipFile(path=repo_path / answers.FILENAME)
    file.record("i-0aaa1111", team="@actually-security")  # code says @payments-platform

    coverage = provenance.attribute(
        inventory_rows, repo_root=repo_path, unallocated_pool=pool, ownership=file
    )
    ec2 = next(a for a in coverage.attributions if a.resource.resource_id == "i-0aaa1111")

    assert ec2.rung is Rung.ASK_HUMAN
    assert ec2.team == "@actually-security"


# --- the tagging plan -------------------------------------------------


def test_plan_emits_a_cli_command_for_click_ops_resources(estate, resources):
    _, repo_path = estate
    inventory_rows, pool = resources

    file = answers.OwnershipFile(path=repo_path / answers.FILENAME)
    file.record("arn:aws:s3:::example-bucket", team="@data-engineering", environment="prod")
    coverage = provenance.attribute(
        inventory_rows, repo_root=repo_path, unallocated_pool=pool, ownership=file
    )

    changes = plan.build(coverage.attributions, file, repo_root=repo_path)
    change = next(c for c in changes if c.resource_id == "arn:aws:s3:::example-bucket")

    assert change.kind == "cli"
    assert change.snippet.startswith("aws s3api put-bucket-tagging")
    assert "example-bucket" in change.snippet
    assert '"Key":"Owner"' in change.snippet


def test_plan_emits_terraform_for_resources_in_code(estate, resources):
    _, repo_path = estate
    inventory_rows, pool = resources

    file = answers.OwnershipFile(path=repo_path / answers.FILENAME)
    file.record("db-prod-1", team="@data-engineering")
    coverage = provenance.attribute(
        inventory_rows, repo_root=repo_path, unallocated_pool=pool, ownership=file
    )

    changes = plan.build(coverage.attributions, file, repo_root=repo_path)
    change = next(c for c in changes if c.resource_id == "db-prod-1")

    assert change.kind == "terraform"
    assert change.code_path == "infra/data/main.tf"
    assert 'Owner = "@data-engineering"' in change.snippet


def test_already_tagged_resources_are_skipped(tmp_path):
    """Re-tagging correct resources is noise in a review."""
    from cloudlens.model.inventory import Resource

    resource = Resource(
        resource_id="i-0abc",
        product_code="AmazonEC2",
        region="us-east-1",
        instance_type=None,
        usage_account_id=None,
        net_amortized_cost=10.0,
        first_seen=None,
        last_seen=None,
        tags={"owner": "@platform"},  # note the lowercase key
    )
    file = answers.OwnershipFile(path=tmp_path / answers.FILENAME)
    file.record("i-0abc", team="@platform")

    coverage = provenance.attribute([resource], ownership=file)
    assert plan.build(coverage.attributions, file) == []


def test_plan_renders_as_reviewable_markdown(estate, resources):
    _, repo_path = estate
    inventory_rows, pool = resources

    file = answers.OwnershipFile(path=repo_path / answers.FILENAME)
    file.record("arn:aws:s3:::example-bucket", team="@data-engineering")
    coverage = provenance.attribute(
        inventory_rows, repo_root=repo_path, unallocated_pool=pool, ownership=file
    )

    rendered = plan.render(plan.build(coverage.attributions, file, repo_root=repo_path))
    assert "Ownership tagging plan" in rendered
    assert "Nothing here has been applied" in rendered
    assert "```bash" in rendered


def test_empty_plan_says_so(tmp_path):
    assert "No tagging changes required" in plan.render([])


# --- CloudTrail rung 8 ------------------------------------------------


def test_lookup_window_excludes_old_resources():
    """The 90-day ceiling is why CloudTrail cannot be the foundation."""
    now = datetime(2026, 8, 6, tzinfo=timezone.utc)

    assert cloudtrail.within_lookup_window(now - timedelta(days=10), now=now)
    assert cloudtrail.within_lookup_window(now - timedelta(days=89), now=now)
    assert not cloudtrail.within_lookup_window(now - timedelta(days=91), now=now)
    assert not cloudtrail.within_lookup_window(now - timedelta(days=800), now=now)
    assert not cloudtrail.within_lookup_window(None, now=now)


def test_naive_timestamps_are_treated_as_utc():
    now = datetime(2026, 8, 6, tzinfo=timezone.utc)
    naive = datetime(2026, 8, 1)  # no tzinfo, as duckdb returns
    assert cloudtrail.within_lookup_window(naive, now=now)


def test_creator_is_extracted_from_a_stubbed_event():
    import boto3
    from botocore.stub import Stubber

    client = boto3.client("cloudtrail", region_name="us-east-1",
                          aws_access_key_id="x", aws_secret_access_key="y")
    event_time = datetime(2026, 7, 1, tzinfo=timezone.utc)

    with Stubber(client) as stubber:
        stubber.add_response(
            "lookup_events",
            {
                "Events": [
                    {
                        "EventName": "RunInstances",
                        "EventTime": event_time,
                        "Username": "deploy-pipeline",
                        "CloudTrailEvent": (
                            '{"userIdentity": {"type": "AssumedRole", '
                            '"arn": "arn:aws:sts::1234:assumed-role/deploy/ci"}}'
                        ),
                    }
                ]
            },
            {
                "LookupAttributes": [
                    {"AttributeKey": "ResourceName", "AttributeValue": "i-0abc"}
                ],
                "MaxResults": 50,
            },
        )
        found = cloudtrail.find_creator(client, "i-0abc")

    assert found is not None
    assert found.event_name == "RunInstances"
    assert found.principal == "deploy-pipeline"
    assert found.principal_type == "AssumedRole"
    assert "RunInstances by deploy-pipeline" in found.description


def test_creation_events_are_preferred_over_later_activity():
    import boto3
    from botocore.stub import Stubber

    client = boto3.client("cloudtrail", region_name="us-east-1",
                          aws_access_key_id="x", aws_secret_access_key="y")

    with Stubber(client) as stubber:
        stubber.add_response(
            "lookup_events",
            {
                "Events": [
                    {
                        "EventName": "DescribeInstances",
                        "EventTime": datetime(2026, 7, 1, tzinfo=timezone.utc),
                        "Username": "someone-reading",
                    },
                    {
                        "EventName": "RunInstances",
                        "EventTime": datetime(2026, 7, 5, tzinfo=timezone.utc),
                        "Username": "the-creator",
                    },
                ]
            },
            {
                "LookupAttributes": [
                    {"AttributeKey": "ResourceName", "AttributeValue": "i-0abc"}
                ],
                "MaxResults": 50,
            },
        )
        found = cloudtrail.find_creator(client, "i-0abc")

    # RunInstances wins despite being later, because it is a creation event.
    assert found.principal == "the-creator"


def test_permission_errors_degrade_to_unknown():
    """This rung is a bonus. A denied lookup must never abort the run."""
    import boto3
    from botocore.stub import Stubber

    client = boto3.client("cloudtrail", region_name="us-east-1",
                          aws_access_key_id="x", aws_secret_access_key="y")

    with Stubber(client) as stubber:
        stubber.add_client_error("lookup_events", service_error_code="AccessDenied")
        assert cloudtrail.find_creator(client, "i-0abc") is None


def test_no_events_returns_nothing():
    import boto3
    from botocore.stub import Stubber

    client = boto3.client("cloudtrail", region_name="us-east-1",
                          aws_access_key_id="x", aws_secret_access_key="y")

    with Stubber(client) as stubber:
        stubber.add_response("lookup_events", {"Events": []}, None)
        assert cloudtrail.find_creator(client, "i-0abc") is None
