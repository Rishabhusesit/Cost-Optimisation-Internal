"""The provenance ladder — who owns this resource, and how do we know?

Ten rungs, walked in order until we have an owner. CloudTrail sits near the
bottom deliberately: its event history is 90 days, so it fails precisely where
attribution matters most — old, forgotten, unowned resources. Code (rung 1)
goes back years.

Every attribution records the rung that produced it, so a report can state
"68% from IaC, 9% from AWS-generated tags, 13% unattributed" rather than a
single unqualified coverage number.

Rungs implemented here (1, 2, 3) need no AWS API access at all — they read the
CUR and the repo. Rungs 4, 5, 7, 8 and 9 require describe calls, Config or
CloudTrail and arrive with the AWS collector. Rung 6 (creation timestamp) is
collected but deliberately never attributes ownership: it says *when*, never
*who*. Rung 10 is the human question, raised by `question_for`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path

from cloudlens.code import git, terraform
from cloudlens.model.inventory import Resource
from cloudlens.ownership import answers
from cloudlens.ownership.answers import OwnershipFile


class Rung(IntEnum):
    """Lower is stronger. Values match DESIGN.md 3.2."""

    IAC = 1
    CLOUDFORMATION = 2
    AWS_TAG = 3
    IAM_ROLE = 4
    NETWORK = 5
    CREATION_TIME = 6
    CONFIG = 7
    CLOUDTRAIL = 8
    TRAIL_HISTORY = 9
    ASK_HUMAN = 10

    @property
    def label(self) -> str:
        return {
            Rung.IAC: "infrastructure as code",
            Rung.CLOUDFORMATION: "CloudFormation stack",
            Rung.AWS_TAG: "AWS-generated tag",
            Rung.IAM_ROLE: "attached IAM role",
            Rung.NETWORK: "network placement",
            Rung.CREATION_TIME: "creation timestamp",
            Rung.CONFIG: "AWS Config",
            Rung.CLOUDTRAIL: "CloudTrail event history",
            Rung.TRAIL_HISTORY: "CloudTrail trail",
            Rung.ASK_HUMAN: "asked a human",
        }[self]


# User tag keys that conventionally carry ownership, best first.
OWNER_TAG_KEYS = ("owner", "team", "service", "application", "app", "project", "cost-center")

# AWS-generated tags that identify the construct that created a resource.
CONSTRUCT_TAG_KEYS = (
    "aws:cloudformation-stack-name",
    "aws:eks-cluster-name",
    "aws:eks-nodegroup-name",
    "aws:autoscaling-group-name",
    "aws:elasticbeanstalk-environment-name",
    "aws:elasticmapreduce-job-flow-id",
    "aws:sagemaker-domain-arn",
    "aws:batch-compute-environment",
)


@dataclass(frozen=True)
class Attribution:
    resource: Resource
    rung: Rung | None
    owner: str | None = None
    team: str | None = None
    evidence: list[str] = field(default_factory=list)
    code_path: str | None = None
    code_line: int | None = None
    terraform_address: str | None = None

    @property
    def attributed(self) -> bool:
        return self.rung is not None

    @property
    def cost(self) -> float:
        return self.resource.net_amortized_cost


@dataclass(frozen=True)
class Coverage:
    """Attribution coverage, by spend rather than by resource count.

    Counting resources flatters the result — most estates have a long tail of
    cheap, well-tagged resources and a few expensive mysteries. Spend is what
    the reader cares about.
    """

    attributions: list[Attribution]
    unallocated_pool: float = 0.0

    @property
    def total_cost(self) -> float:
        return sum(a.cost for a in self.attributions) + self.unallocated_pool

    @property
    def attributed_cost(self) -> float:
        return sum(a.cost for a in self.attributions if a.attributed)

    @property
    def attributed_fraction(self) -> float:
        total = self.total_cost
        return self.attributed_cost / total if total else 0.0

    def by_rung(self) -> dict[Rung, float]:
        out: dict[Rung, float] = {}
        for a in self.attributions:
            if a.rung is not None:
                out[a.rung] = out.get(a.rung, 0.0) + a.cost
        return dict(sorted(out.items()))

    @property
    def unattributed(self) -> list[Attribution]:
        """Worst offenders first — this is the list a human gets asked about."""
        return sorted(
            (a for a in self.attributions if not a.attributed),
            key=lambda a: a.cost,
            reverse=True,
        )


def attribute(
    resources: list[Resource],
    *,
    repo_root: str | Path | None = None,
    unallocated_pool: float = 0.0,
    ownership: OwnershipFile | None = None,
) -> Coverage:
    """Walk the ladder for every resource."""
    index = None
    codeowners = git.CodeOwners(rules=[])
    repo = Path(repo_root) if repo_root else None

    if repo and repo.exists():
        index = terraform.build_index(repo)
        codeowners = git.load_codeowners(repo)

    if ownership is None:
        ownership = answers.load(repo)

    return Coverage(
        attributions=[
            _attribute_one(r, index, codeowners, repo, ownership) for r in resources
        ],
        unallocated_pool=unallocated_pool,
    )


def _attribute_one(
    resource: Resource,
    index: terraform.CodeIndex | None,
    codeowners: git.CodeOwners,
    repo: Path | None,
    ownership: OwnershipFile,
) -> Attribution:
    # The code location is resolved first regardless of which rung ends up
    # answering. Ownership and *where to change it* are different questions: a
    # human may tell us who owns a resource, but only the code join can say
    # which file to edit — and without that we would emit an out-of-band CLI
    # command for something that is sitting in Terraform.
    located = _locate_in_code(resource, index, codeowners, repo)

    # --- rung 10, checked first: a human already told us ---------------
    # Rung numbers order rungs by *cost to obtain*, not by reliability. A
    # recorded answer was the most expensive to get and is the most reliable,
    # so it is consulted before any inference and never re-asked.
    recorded = ownership.resolve(resource.resource_id)
    if recorded is not None:
        entry, how = recorded
        evidence = [f"ownership file: {how}"]
        if getattr(entry, "answered_by", None):
            evidence.append(f"answered by {entry.answered_by}")
        if entry.note:
            evidence.append(entry.note)
        if located:
            evidence.append(f"declared at {located.code_path}:{located.code_line}")
        return Attribution(
            resource=resource,
            rung=Rung.ASK_HUMAN,
            owner=entry.owner,
            team=entry.team,
            evidence=evidence,
            code_path=located.code_path if located else None,
            code_line=located.code_line if located else None,
            terraform_address=located.address if located else None,
        )

    # --- rung 1: infrastructure as code --------------------------------
    if located is not None:
        owner = located.owner
        evidence = list(located.evidence)

        # Blame is only worth the subprocess when nothing cheaper named an owner.
        if owner is None and located.declaration and repo and git.is_repo(repo):
            authorship = git.blame(repo, located.declaration.file, located.code_line)
            if authorship and authorship.author:
                owner = authorship.author
                evidence.append(
                    f"last changed by {authorship.author}"
                    + (f" in {authorship.commit}" if authorship.commit else "")
                )

        return Attribution(
            resource=resource,
            rung=Rung.IAC,
            owner=owner,
            team=located.team,
            evidence=evidence,
            code_path=located.code_path,
            code_line=located.code_line,
            terraform_address=located.address,
        )

    # --- rung 2: CloudFormation stack ----------------------------------
    stack = resource.tags.get("aws:cloudformation-stack-name")
    if stack:
        return Attribution(
            resource=resource,
            rung=Rung.CLOUDFORMATION,
            team=stack,
            evidence=[f"aws:cloudformation-stack-name = {stack}"],
        )

    # --- rung 3: AWS-generated construct tags --------------------------
    for key in CONSTRUCT_TAG_KEYS:
        value = resource.tags.get(key)
        if value:
            return Attribution(
                resource=resource,
                rung=Rung.AWS_TAG,
                team=value,
                evidence=[f"{key} = {value}"],
            )

    # User-applied ownership tags are weaker than code but stronger than
    # nothing; stale tags confidently attribute cost to the wrong team, so they
    # are recorded at the same rung with the tag named as evidence.
    for key in OWNER_TAG_KEYS:
        value = resource.tags.get(key)
        if value:
            return Attribution(
                resource=resource,
                rung=Rung.AWS_TAG,
                owner=value,
                team=value,
                evidence=[f"tag {key} = {value} (user-applied, unverified)"],
            )

    # --- rung 6: creation timestamp ------------------------------------
    # Gives *when*, never *who* — so it does not attribute ownership. It is
    # recorded as evidence for the human question at rung 10.
    return Attribution(
        resource=resource,
        rung=None,
        evidence=(
            [f"first billed {resource.first_seen:%Y-%m-%d}"]
            if resource.first_seen
            else []
        ),
    )


@dataclass(frozen=True)
class _Located:
    """Where a resource is declared, independent of who owns it."""

    address: str
    declaration: terraform.Declaration | None
    code_path: str | None
    code_line: int | None
    team: str | None
    owner: str | None
    evidence: list[str]


def _locate_in_code(
    resource: Resource,
    index: terraform.CodeIndex | None,
    codeowners: git.CodeOwners,
    repo: Path | None,
) -> _Located | None:
    """Resolve a resource to its declaration, without running git blame."""
    if index is None:
        return None
    hit = index.lookup(resource.resource_id)
    if hit is None:
        return None

    state, declaration = hit
    evidence = [f"terraform state: {state.address}"]
    code_path = code_line = None
    team = None

    if declaration is not None:
        code_path = _relative(declaration.file, repo)
        code_line = declaration.line
        evidence.append(f"declared at {code_path}:{code_line}")

        owners = codeowners.owners_for(code_path)
        if owners:
            team = owners[0]
            evidence.append(f"CODEOWNERS: {' '.join(owners)}")

    return _Located(
        address=state.address,
        declaration=declaration,
        code_path=code_path,
        code_line=code_line,
        team=team,
        owner=None,
        evidence=evidence,
    )


def _relative(path: Path, repo: Path | None) -> str:
    if repo is None:
        return str(path)
    try:
        return str(path.resolve().relative_to(repo.resolve()))
    except ValueError:
        return str(path)


def question_for(attribution: Attribution) -> str:
    """The one-line question a human can actually answer (rung 10).

    Everything already inferred is filled in, so the person is asked only what
    we genuinely cannot determine.
    """
    r = attribution.resource
    parts = [f"`{r.resource_id}`"]
    if r.product_code:
        parts.append(f"({r.product_code})")
    if r.first_seen:
        parts.append(f"first billed {r.first_seen:%d %b %Y}")
    if r.region:
        parts.append(f"in {r.region}")
    parts.append(f"— ${r.net_amortized_cost:,.2f} over the period.")
    parts.append("No code reference found. Which team owns this, and is it still needed?")
    return " ".join(parts)
