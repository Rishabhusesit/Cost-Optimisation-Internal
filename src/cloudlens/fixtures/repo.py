"""Synthetic IaC repo matching the synthetic CUR.

Deliberately imperfect, because real estates are:

  i-0aaa1111  declared in Terraform, owned via CODEOWNERS   -> rung 1
  db-prod-1   declared in Terraform, different team          -> rung 1
  vol-0gp2..  declared in Terraform (a gp2 volume to migrate)  -> rung 1
  nat-0idle.. declared in Terraform (an idle NAT gateway)       -> rung 1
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

resource "aws_ebs_volume" "orders_data" {
  availability_zone = "us-east-1a"
  size              = 500
  type              = "gp2"
}

resource "aws_nat_gateway" "orders_egress" {
  allocation_id = "eipalloc-0nat"
  subnet_id     = "subnet-0abc"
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
