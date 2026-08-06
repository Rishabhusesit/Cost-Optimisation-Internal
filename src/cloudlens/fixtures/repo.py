"""Synthetic IaC repo matching the synthetic CUR.

Deliberately imperfect, because real estates are:

  i-0aaa1111  declared in Terraform, owned via CODEOWNERS   -> rung 1
  db-prod-1   declared in Terraform, different team          -> rung 1
  vol-0gp2..  declared in Terraform (a gp2 volume to migrate)  -> rung 1
  nat-0idle.. declared in Terraform (an idle NAT gateway)       -> rung 1
  nat-0shap.. declared in Terraform (busy only in office hours) -> rung 1
  i-0uatwor.. declared in Terraform (office hours, and stoppable) -> rung 1
  i-0bbb2222  NOT in code — click-ops, but carries an ASG tag   -> rung 3
  eipalloc-.. NOT in code — an orphaned Elastic IP              -> unattributed
  s3 bucket   NOT in code, no useful tags                       -> unattributed

The last two exist so the residual is exercised: "resources resolving to
nothing" is a product feature, not a gap, and the coverage report has to be
honest about it.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

MAIN_TF = '''\
# Order processing platform

resource "aws_instance" "orders_worker" {
  ami           = "ami-0abc123"
  instance_type = "m5.xlarge"

  tags = {
    Name = "orders-worker"
  }
}

resource "aws_security_group" "orders" {
  name = "orders-sg"
}

resource "aws_instance" "uat_worker" {
  ami           = "ami-0abc123"
  instance_type = "t3.large"

  tags = {
    Name = "uat-worker"
  }
}

resource "aws_ebs_volume" "orders_data" {
  availability_zone = "us-east-1a"
  size              = 500
  type              = "gp2"
}

resource "aws_nat_gateway" "orders_egress" {
  allocation_id = "eipalloc-0nat"
  subnet_id     = "subnet-0abc"
}

resource "aws_nat_gateway" "orders_egress_b" {
  allocation_id = "eipalloc-0natb"
  subnet_id     = "subnet-0def"
}
'''

DATA_TF = '''\
# Reporting database

resource "aws_db_instance" "reporting" {
  identifier     = "db-prod-1"
  instance_class = "db.r5.large"
  engine         = "postgres"
}
'''

CODEOWNERS = """\
# Ownership by path
infra/orders/      @payments-platform
infra/data/        @data-engineering
"""

STATE = {
    "version": 4,
    "terraform_version": "1.9.5",
    "resources": [
        {
            "mode": "managed",
            "type": "aws_instance",
            "name": "orders_worker",
            "instances": [
                {
                    "attributes": {
                        "id": "i-0aaa1111",
                        "arn": "arn:aws:ec2:us-east-1:444455556666:instance/i-0aaa1111",
                        "instance_type": "m5.xlarge",
                    }
                }
            ],
        },
        {
            "mode": "managed",
            "type": "aws_db_instance",
            "name": "reporting",
            "instances": [
                {
                    "attributes": {
                        "id": "db-prod-1",
                        "identifier": "db-prod-1",
                        "instance_class": "db.r5.large",
                    }
                }
            ],
        },
        {
            "mode": "managed",
            "type": "aws_instance",
            "name": "uat_worker",
            "instances": [{"attributes": {"id": "i-0uatworker"}}],
        },
        {
            "mode": "managed",
            "type": "aws_ebs_volume",
            "name": "orders_data",
            "instances": [{"attributes": {"id": "vol-0gp2legacy", "type": "gp2"}}],
        },
        {
            "mode": "managed",
            "type": "aws_nat_gateway",
            "name": "orders_egress",
            "instances": [{"attributes": {"id": "nat-0idle99"}}],
        },
        {
            "mode": "managed",
            "type": "aws_nat_gateway",
            "name": "orders_egress_b",
            "instances": [{"attributes": {"id": "nat-0shaped1"}}],
        },
        {
            # A data source must never be treated as a billable resource.
            "mode": "data",
            "type": "aws_ami",
            "name": "ubuntu",
            "instances": [{"attributes": {"id": "ami-0abc123"}}],
        },
    ],
}


def generate(root: str | Path, *, git_init: bool = True) -> Path:
    """Write the repo and, optionally, give it real git history."""
    root = Path(root)
    (root / "infra" / "orders").mkdir(parents=True, exist_ok=True)
    (root / "infra" / "data").mkdir(parents=True, exist_ok=True)

    (root / "infra" / "orders" / "main.tf").write_text(MAIN_TF)
    (root / "infra" / "data" / "main.tf").write_text(DATA_TF)
    (root / "CODEOWNERS").write_text(CODEOWNERS)
    (root / "terraform.tfstate").write_text(json.dumps(STATE, indent=2))

    if git_init:
        _git_history(root)
    return root


def _git_history(root: Path) -> None:
    """A real commit, so `git blame` has something to report."""
    env = {
        "GIT_AUTHOR_NAME": "Priya Raman",
        "GIT_AUTHOR_EMAIL": "priya@example.com",
        "GIT_COMMITTER_NAME": "Priya Raman",
        "GIT_COMMITTER_EMAIL": "priya@example.com",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "HOME": str(root),
    }
    steps = (
        ["git", "init", "-q", "-b", "main"],
        ["git", "add", "-A"],
        ["git", "commit", "-q", "-m", "Add orders and reporting infrastructure"],
    )
    for step in steps:
        subprocess.run(
            step, cwd=root, env=env, capture_output=True, text=True, check=False
        )


# A Terraform plan adding capacity to the orders module — the input to the PR
# integration. Deliberately mixes the priceable with the unpriceable, because a
# real plan does: one instance we have rates for, one instance type this account
# has never run, and a resource type we have no cost model for at all.
PLAN = {
    "format_version": "1.2",
    "terraform_version": "1.9.5",
    "resource_changes": [
        {
            "address": "aws_instance.orders_worker",
            "type": "aws_instance",
            "name": "orders_worker",
            "change": {
                "actions": ["update"],
                "before": {"instance_type": "m5.xlarge"},
                "after": {"instance_type": "c5.2xlarge"},
            },
        },
        {
            "address": "aws_ebs_volume.orders_data",
            "type": "aws_ebs_volume",
            "name": "orders_data",
            "change": {
                "actions": ["create"],
                "before": None,
                "after": {"size": 500, "type": "gp2"},
            },
        },
        {
            # An instance type this account has never run: unpriceable, and we
            # say so rather than reaching for a public price list.
            "address": "aws_instance.gpu_trainer",
            "type": "aws_instance",
            "name": "gpu_trainer",
            "change": {
                "actions": ["create"],
                "before": None,
                "after": {"instance_type": "p4d.24xlarge"},
            },
        },
        {
            # No cost model for this resource type at all.
            "address": "aws_security_group.orders",
            "type": "aws_security_group",
            "name": "orders",
            "change": {"actions": ["create"], "before": None, "after": {}},
        },
        {
            "address": "aws_nat_gateway.orders_egress",
            "type": "aws_nat_gateway",
            "name": "orders_egress",
            "change": {
                "actions": ["delete"],
                "before": {"allocation_id": "eipalloc-0nat", "subnet_id": "subnet-0abc"},
                "after": None,
            },
        },
    ],
}


def write_plan(root: str | Path) -> Path:
    """Write the plan JSON alongside the repo."""
    path = Path(root) / "tfplan.json"
    path.write_text(json.dumps(PLAN, indent=2))
    return path
