"""Tests for HCL editing and patch generation.

The safety cases matter most. A tool that silently corrupts someone's Terraform
to save $8/month does more damage than one that finds nothing at all.
"""

from __future__ import annotations

import pytest

from cloudlens.analyze import engine
from cloudlens.analyze.findings import Confidence, Finding, Risk, WasteClass
from cloudlens.fix import hcl
from cloudlens.fix import patch as fixer
from cloudlens.fixtures import repo as repo_fixture
from cloudlens.fixtures import synth
from cloudlens.ingest import cur
from cloudlens.model import inventory, provenance
from cloudlens.store import Store

SAMPLE = '''\
resource "aws_ebs_volume" "data" {
  availability_zone = "us-east-1a"
  size              = 500
  type              = "gp2"

  tags = {
    type = "should-not-be-touched"
  }
}

resource "aws_ebs_volume" "other" {
  type = "gp2"
}
'''


# --- HCL editing ------------------------------------------------------


def test_block_extent_finds_the_closing_brace():
    lines = SAMPLE.splitlines(keepends=True)
    start, end = hcl.block_extent(lines, 1)
    assert start == 0
    assert lines[end - 1].strip() == "}"
    assert end == 9  # the nested tags block does not end it early


def test_attribute_is_rewritten_in_place():
    result = hcl.set_attribute(SAMPLE, 1, "type", "gp3", expect="gp2")
    assert result is not None
    edited, edit = result

    assert '  type              = "gp3"' in edited
    assert edit.line == 4


def test_alignment_and_surrounding_bytes_are_preserved():
    """Reformatting someone's Terraform is how a tool gets reverted."""
    edited, _ = hcl.set_attribute(SAMPLE, 1, "type", "gp3", expect="gp2")

    before = SAMPLE.splitlines()
    after = edited.splitlines()
    assert len(before) == len(after)
    for index, (old, new) in enumerate(zip(before, after)):
        if index == 3:
            assert old.replace("gp2", "gp3") == new  # only the value changed
        else:
            assert old == new


def test_nested_block_attribute_is_not_touched():
    """`type` inside the tags block is a different thing entirely."""
    edited, edit = hcl.set_attribute(SAMPLE, 1, "type", "gp3", expect="gp2")
    assert edit.line == 4
    assert 'type = "should-not-be-touched"' in edited


def test_only_the_targeted_block_changes():
    edited, _ = hcl.set_attribute(SAMPLE, 1, "type", "gp3", expect="gp2")
    # The second volume, also gp2, must be left alone.
    assert edited.count('"gp2"') == 1


def test_unexpected_current_value_refuses_to_edit():
    """Acting on code that changed underneath us is how things break."""
    assert hcl.set_attribute(SAMPLE, 1, "type", "gp3", expect="io2") is None


def test_missing_attribute_returns_nothing():
    assert hcl.set_attribute(SAMPLE, 1, "iops", "3000") is None


def test_braces_in_strings_do_not_confuse_block_matching():
    source = '''\
resource "aws_instance" "x" {
  user_data = "echo ${BRACE} { not a block"
  type      = "gp2"
}
'''
    result = hcl.set_attribute(source, 1, "type", "gp3", expect="gp2")
    assert result is not None
    assert '"gp3"' in result[0]


def test_braces_in_comments_do_not_confuse_block_matching():
    source = '''\
resource "aws_ebs_volume" "x" {
  # a brace in a comment { should be ignored
  type = "gp2"
}
'''
    result = hcl.set_attribute(source, 1, "type", "gp3", expect="gp2")
    assert result is not None
    assert '"gp3"' in result[0]


def test_trailing_comment_is_preserved():
    source = 'resource "aws_ebs_volume" "x" {\n  type = "gp2"  # legacy\n}\n'
    edited, _ = hcl.set_attribute(source, 1, "type", "gp3", expect="gp2")
    assert "# legacy" in edited


# --- patch generation -------------------------------------------------


@pytest.fixture(scope="session")
def estate(tmp_path_factory):
    root = tmp_path_factory.mktemp("fix-estate")
    cur_path, _ = synth.generate(root / "cur")
    repo_path = repo_fixture.generate(root / "repo")
    return cur_path, repo_path


@pytest.fixture
def findings(estate):
    cur_path, repo_path = estate
    with Store() as store:
        ingested = cur.ingest(store, str(cur_path))
        coverage = provenance.attribute(
            inventory.build(store, ingested.schema), repo_root=repo_path
        )
        yield engine.run(
            store, attributions=coverage.attributions,
            months=len(ingested.billing_periods),
        ), repo_path


def test_gp2_finding_produces_a_real_diff(findings):
    found, repo_path = findings
    gp2 = next(f for f in found if f.rule_id == "gp2-to-gp3")
    result = fixer.build(gp2, gp2.detail.get("_patch"), repo_root=repo_path)

    assert result.kind == "diff"
    assert '-  type              = "gp2"' in result.diff
    assert '+  type              = "gp3"' in result.diff
    assert result.file == "infra/orders/main.tf"


def test_patch_carries_risk_rollback_and_failure(findings):
    """The implementation gap is a confidence problem, not an information one."""
    found, repo_path = findings
    gp2 = next(f for f in found if f.rule_id == "gp2-to-gp3")
    result = fixer.build(gp2, gp2.detail.get("_patch"), repo_root=repo_path)

    assert result.risk == "low"
    assert result.blast_radius
    assert result.rollback
    assert result.failure_statement


def test_command_template_is_filled(findings):
    found, repo_path = findings
    eip = next(f for f in found if f.rule_id == "idle-elastic-ip")
    result = fixer.build(eip, eip.detail.get("_patch"), repo_root=repo_path)

    assert result.kind == "command"
    assert "{" not in result.command, "a template placeholder was left unrendered"
    assert "eipalloc-0idle01" in result.command


def test_finding_without_a_patch_is_marked_manual(findings):
    found, repo_path = findings
    nat = next(f for f in found if f.rule_id == "idle-nat-gateway")
    result = fixer.build(nat, nat.detail.get("_patch"), repo_root=repo_path)

    assert result.kind == "manual"
    assert not result.applicable
    assert "human decision" in result.reason_unavailable


def test_click_ops_resource_says_there_is_no_code(estate):
    """No Terraform to change is itself worth knowing."""
    _, repo_path = estate
    orphan = Finding(
        id="x-001", rule_id="gp2-to-gp3", title="t",
        waste_class=WasteClass.PRICE, monthly_saving=5.0,
        confidence=Confidence.DERIVED, risk=Risk.LOW, evidence=[],
        blast_radius="b", rollback="r", failure_statement="f", fix="fix",
        resource_id="vol-clickops",
    )
    result = fixer.build(
        orphan, {"kind": "attribute", "attribute": "type", "from": "gp2", "to": "gp3"},
        repo_root=repo_path,
    )
    assert result.kind == "manual"
    assert "not declared in any Terraform" in result.reason_unavailable


def test_drifted_code_refuses_to_patch(estate, tmp_path):
    """If the value already changed, we will not guess at an edit."""
    _, repo_path = estate
    drifted = tmp_path / "infra" / "orders"
    drifted.mkdir(parents=True)
    (drifted / "main.tf").write_text(
        'resource "aws_ebs_volume" "orders_data" {\n  type = "io2"\n}\n'
    )

    finding = Finding(
        id="x-001", rule_id="gp2-to-gp3", title="t",
        waste_class=WasteClass.PRICE, monthly_saving=5.0,
        confidence=Confidence.DERIVED, risk=Risk.LOW, evidence=[],
        blast_radius="b", rollback="r", failure_statement="f", fix="fix",
        code_path="infra/orders/main.tf", code_line=1,
    )
    result = fixer.build(
        finding, {"kind": "attribute", "attribute": "type", "from": "gp2", "to": "gp3"},
        repo_root=tmp_path,
    )
    assert result.kind == "manual"
    assert "may have changed since the scan" in result.reason_unavailable


# --- applying ---------------------------------------------------------


def test_apply_writes_the_file(findings, tmp_path):
    found, repo_path = findings
    gp2 = next(f for f in found if f.rule_id == "gp2-to-gp3")

    # Work on a copy so the session fixture is not mutated.
    import shutil

    workdir = tmp_path / "repo"
    shutil.copytree(repo_path, workdir)

    result = fixer.build(gp2, gp2.detail.get("_patch"), repo_root=workdir)
    written = fixer.apply(result, repo_root=workdir)

    assert written is not None
    assert '"gp3"' in written.read_text()
    assert '"gp2"' not in written.read_text()


def test_apply_refuses_when_the_file_has_moved_on(findings, tmp_path):
    """Strict context: refuse rather than corrupt."""
    found, repo_path = findings
    gp2 = next(f for f in found if f.rule_id == "gp2-to-gp3")
    result = fixer.build(gp2, gp2.detail.get("_patch"), repo_root=repo_path)

    workdir = tmp_path / "repo" / "infra" / "orders"
    workdir.mkdir(parents=True)
    (workdir / "main.tf").write_text("something else entirely\n")

    assert fixer.apply(result, repo_root=tmp_path / "repo") is None
    assert (workdir / "main.tf").read_text() == "something else entirely\n"


def test_apply_ignores_non_diff_patches(findings, repo_root=None):
    found, repo_path = findings
    eip = next(f for f in found if f.rule_id == "idle-elastic-ip")
    result = fixer.build(eip, eip.detail.get("_patch"), repo_root=repo_path)
    assert fixer.apply(result, repo_root=repo_path) is None


# --- rendering --------------------------------------------------------


def test_render_states_nothing_was_applied(findings):
    found, repo_path = findings
    patches = [fixer.build(f, f.detail.get("_patch"), repo_root=repo_path) for f in found]
    rendered = fixer.render(patches)

    assert "Nothing has been applied" in rendered
    assert "```diff" in rendered
    assert "Blast radius" in rendered
    assert "Needs a human decision" in rendered


def test_render_orders_by_saving(findings):
    found, repo_path = findings
    patches = [fixer.build(f, f.detail.get("_patch"), repo_root=repo_path) for f in found]
    rendered = fixer.render(patches)

    gp2_at = rendered.find("gp2 volumes")
    eip_at = rendered.find("Elastic IP")
    assert 0 < gp2_at < eip_at  # $8.40 before $3.02
