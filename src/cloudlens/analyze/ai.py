"""AI and LLM cost analysis, from source code.

This is architecturally different from every other analyzer here. The rest run
SQL over the CUR, because the waste is visible in the bill. Agentic and
generative AI waste mostly is not: a missing stopping condition on a reasoning
loop, an uncapped prompt, an unbounded retrieval — none of these appear as a
line item until the month they cost five figures.

AWS's own Prescriptive Guidance names the drivers precisely: "tool invocation
sprawl", "unbounded event loops", "prompt length and verbosity", "RAG retrieval
scope". Every one is a fact about a source file. No billing API can see them,
and no cost tool on the market looks.

Two deliberate constraints:

  *Deterministic.* Detection is AST analysis, not a model deciding what looks
  risky. "You don't need AI for this" was fair criticism, and a cost tool that
  bills you for inference to find your inference bill is absurd.

  *Honest about money.* Most of these have no measurable saving — the exposure
  is unbounded by definition. We report them as bounded findings contextualised
  by the account's actual LLM spend, never as a confident dollar figure.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

from cloudlens.analyze.findings import Confidence, Finding, Risk, WasteClass

SKIP_DIRS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".tox",
    "site-packages", "dist", "build", ".mypy_cache", ".pytest_cache",
}

# Method names that invoke a model. Matched on the attribute chain tail, so
# `client.messages.create`, `bedrock.invoke_model` and
# `openai.chat.completions.create` all resolve.
_INVOCATION_TAILS = {
    ("messages", "create"),
    ("completions", "create"),
    ("chat", "create"),
}
_INVOCATION_NAMES = {
    "invoke_model",
    "invoke_model_with_response_stream",
    "converse",
    "converse_stream",
    "invoke_agent",
    "generate_content",
    "complete",
}

# Retrieval calls whose scope should be bounded.
_RETRIEVAL_NAMES = {
    "similarity_search",
    "similarity_search_with_score",
    "max_marginal_relevance_search",
    "retrieve",
    "query",
    "search",
}
_RETRIEVAL_LIMIT_KWARGS = {"k", "top_k", "topk", "n_results", "limit", "max_results"}

# Premium-tier model identifiers. Presence alone is not a finding; a codebase
# where *every* invocation uses one is, because it means no cheap path exists.
_PREMIUM_MARKERS = ("opus", "gpt-4", "premier", "ultra", "-o1", "sonnet-4")
_ECONOMY_MARKERS = ("haiku", "mini", "nano", "micro", "lite", "flash", "small")

_TOKEN_LIMIT_KWARGS = {"max_tokens", "max_output_tokens", "maxTokens", "max_tokens_to_sample"}


@dataclass(frozen=True)
class CodeIssue:
    rule_id: str
    title: str
    file: str
    line: int
    detail: str
    risk: Risk
    fix: str
    blast_radius: str
    rollback: str
    failure_statement: str
    best_practice: str
    evidence: list[str]


def scan(root: str | Path) -> list[CodeIssue]:
    """Walk a repo and return every AI cost issue found."""
    root = Path(root)
    issues: list[CodeIssue] = []

    for path in sorted(root.rglob("*.py")):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        try:
            tree = ast.parse(path.read_text(), filename=str(path))
        except (SyntaxError, OSError, UnicodeDecodeError):
            # A file we cannot parse is not a finding; say nothing rather than
            # guessing from a regex.
            continue

        relative = _relative(path, root)
        issues.extend(_scan_module(tree, relative))

    issues.extend(_scan_model_tiering(root))
    return issues


def _relative(path: Path, root: Path) -> str:
    try:
        return str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(path)


def _scan_module(tree: ast.AST, path: str) -> list[CodeIssue]:
    issues: list[CodeIssue] = []
    invocations = [n for n in ast.walk(tree) if _is_invocation(n)]

    for call in invocations:
        issues.extend(_check_token_cap(call, path))
    for call in ast.walk(tree):
        if _is_retrieval(call):
            issues.extend(_check_retrieval_scope(call, path))

    issues.extend(_check_unbounded_loops(tree, path))
    return issues


# --- detection helpers ------------------------------------------------


def _attribute_chain(node: ast.AST) -> tuple[str, ...]:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return tuple(reversed(parts))


def _is_invocation(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    chain = _attribute_chain(node.func)
    if not chain:
        return False
    if chain[-1] in _INVOCATION_NAMES:
        return True
    return len(chain) >= 2 and tuple(chain[-2:]) in _INVOCATION_TAILS


def _is_retrieval(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    chain = _attribute_chain(node.func)
    return bool(chain) and chain[-1] in _RETRIEVAL_NAMES and len(chain) >= 2


def _keywords(call: ast.Call) -> set[str]:
    names = {kw.arg for kw in call.keywords if kw.arg}
    # A **kwargs splat means we cannot see what is passed; assume the caller
    # knows what they are doing rather than raising a false positive.
    if any(kw.arg is None for kw in call.keywords):
        names.add("**")
    # Bedrock passes a JSON body; look inside a dict literal for the cap.
    for kw in call.keywords:
        if kw.arg in ("body", "inferenceConfig", "generation_config") and isinstance(
            kw.value, ast.Dict
        ):
            names.update(
                key.value
                for key in kw.value.keys
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            )
    return names


# --- the checks -------------------------------------------------------


def _check_token_cap(call: ast.Call, path: str) -> list[CodeIssue]:
    keywords = _keywords(call)
    if keywords & _TOKEN_LIMIT_KWARGS or "**" in keywords:
        return []

    return [
        CodeIssue(
            rule_id="llm-no-output-cap",
            title="Model invoked with no cap on output length",
            file=path,
            line=call.lineno,
            detail="no max_tokens",
            risk=Risk.MEDIUM,
            best_practice="AWS Well-Architected Generative AI Lens — cost-aware prompting",
            evidence=[
                f"Model invocation at {path}:{call.lineno} passes no "
                "max_tokens / max_output_tokens",
                "Output tokens are billed per token and typically cost several "
                "times more than input tokens",
                "Without a cap, a single malformed prompt can generate to the "
                "model's context limit",
            ],
            fix="Set max_tokens to the largest response the caller can actually use.",
            blast_radius="Responses longer than the cap are truncated; set it above your p99 response length.",
            rollback="Raise or remove the parameter.",
            failure_statement="If a legitimate use case needs long output — document generation, long-form summarisation — too low a cap truncates it mid-sentence.",
        )
    ]


def _check_retrieval_scope(call: ast.Call, path: str) -> list[CodeIssue]:
    keywords = _keywords(call)
    if keywords & _RETRIEVAL_LIMIT_KWARGS or "**" in keywords:
        return []
    # A positional limit is common: similarity_search(query, 5)
    if len(call.args) >= 2:
        return []

    return [
        CodeIssue(
            rule_id="rag-unbounded-retrieval",
            title="Retrieval with no limit on how many documents are returned",
            file=path,
            line=call.lineno,
            detail="no top_k",
            risk=Risk.MEDIUM,
            best_practice="AWS Well-Architected Generative AI Lens — cost-informed vector stores",
            evidence=[
                f"Retrieval call at {path}:{call.lineno} sets no k / top_k limit",
                "Every retrieved document is injected into the prompt and billed "
                "as input tokens on each request",
                "AWS guidance is explicit: 'unbounded documents in a knowledge "
                "base can balloon context'",
            ],
            fix="Set top_k, and add a metadata filter so only the relevant partition is searched.",
            blast_radius="Too low a limit reduces answer quality — tune against an evaluation set, not by guesswork.",
            rollback="Raise the limit or remove the filter.",
            failure_statement="If answers depend on synthesising many documents, cutting retrieval too aggressively degrades them in ways that are hard to notice.",
        )
    ]


def _check_unbounded_loops(tree: ast.AST, path: str) -> list[CodeIssue]:
    """The one that produces the five-figure surprise.

    An agent loop with no iteration ceiling: plan, execute, verify, reflect,
    repeat — and nothing counting the laps. AWS's Agentic AI Lens calls out
    exactly this: reasoning cycles consume tokens through iterative loops, and
    autonomous tool invocations generate unpredictable cost spikes.
    """
    issues = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.While):
            continue
        if not _is_unconditional(node.test):
            continue
        if not any(_is_invocation(inner) for inner in ast.walk(node)):
            continue
        if _has_iteration_guard(node):
            continue

        issues.append(
            CodeIssue(
                rule_id="agent-no-stopping-condition",
                title="Agent loop invokes a model with no iteration ceiling",
                file=path,
                line=node.lineno,
                detail="unbounded loop",
                risk=Risk.HIGH,
                best_practice="AWS Well-Architected Agentic AI Lens — agent cost governance",
                evidence=[
                    f"`while True` at {path}:{node.lineno} contains a model "
                    "invocation and no counter-based exit",
                    "Every iteration bills a full request, and a loop that fails "
                    "to converge bills until something else stops it",
                    "This is the failure mode that produces a surprise invoice "
                    "rather than a gradual drift",
                ],
                fix="Add a maximum iteration count, and treat exhausting it as a failure the caller can see.",
                blast_radius="Tasks legitimately needing more iterations than the ceiling will fail instead of completing.",
                rollback="Raise the ceiling.",
                failure_statement="If a real workload routinely needs many iterations, too low a ceiling turns a slow success into a hard failure — set it from observed behaviour, not a guess.",
            )
        )
    return issues


def _is_unconditional(test: ast.AST) -> bool:
    return isinstance(test, ast.Constant) and test.value is True


def _has_iteration_guard(loop: ast.While) -> bool:
    """Whether anything in the loop bounds the number of iterations.

    Deliberately generous. False negatives cost us a finding; false positives
    cost us the user's trust, and a tool that flags a loop which is already
    safe gets uninstalled faster than one that misses a defect.

    Three shapes count as guarded:
      - a counter incremented in the loop and compared against anything
        (`turns += 1` … `if turns > MAX_TURNS`) — the limit is very often a
        named constant, not a literal, so comparing only against numbers
        misses most real code
      - any comparison against a numeric literal
      - a bounded iterator (range, islice)
    """
    counters = {
        node.target.id
        for node in ast.walk(loop)
        if isinstance(node, ast.AugAssign)
        and isinstance(node.op, ast.Add)
        and isinstance(node.target, ast.Name)
    }

    for node in ast.walk(loop):
        if isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            if counters and any(
                isinstance(operand, ast.Name) and operand.id in counters
                for operand in operands
            ):
                return True
            if any(
                isinstance(operand, ast.Constant)
                and isinstance(operand.value, (int, float))
                and not isinstance(operand.value, bool)
                for operand in node.comparators
            ):
                return True
        if isinstance(node, ast.Call):
            chain = _attribute_chain(node.func)
            if chain and chain[-1] in ("range", "islice"):
                return True
    return False


def _scan_model_tiering(root: Path) -> list[CodeIssue]:
    """Whether the codebase has any cheap path at all.

    A single premium model on every request is the most common and most
    expensive AI cost mistake. AWS guidance: "route low-complexity prompts to
    a smaller model and escalate only when confidence is low."
    """
    premium: list[tuple[str, int, str]] = []
    economy = False

    for path in sorted(root.rglob("*.py")):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        try:
            tree = ast.parse(path.read_text(), filename=str(path))
        except (SyntaxError, OSError, UnicodeDecodeError):
            continue

        relative = _relative(path, root)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            value = node.value.lower()
            if any(marker in value for marker in _ECONOMY_MARKERS):
                economy = True
            elif any(marker in value for marker in _PREMIUM_MARKERS):
                premium.append((relative, node.lineno, node.value))

    if not premium or economy:
        return []

    path, line, model = premium[0]
    return [
        CodeIssue(
            rule_id="llm-no-model-tiering",
            title="Every request goes to a premium model",
            file=path,
            line=line,
            detail=model,
            risk=Risk.LOW,
            best_practice="AWS Well-Architected Generative AI Lens — model selection",
            evidence=[
                f"{len(premium)} reference(s) to premium-tier models, and no "
                "reference to a cheaper tier anywhere in the codebase",
                f"First seen at {path}:{line} ({model})",
                "Per-token pricing between tiers commonly differs by 5-20x",
            ],
            fix="Route simple requests to a smaller model and escalate to the premium tier only when confidence is low.",
            blast_radius="Quality drops on requests routed to the smaller model — measure against an evaluation set before rolling out.",
            rollback="Route everything back to the premium model.",
            failure_statement="If every request genuinely needs frontier reasoning, tiering adds a routing hop and a quality risk for no saving.",
        )
    ]


# --- turning issues into findings -------------------------------------


def to_findings(
    issues: list[CodeIssue], *, monthly_llm_spend: float = 0.0
) -> list[Finding]:
    """Convert code issues into findings, contextualised by real spend.

    These carry no measurable saving: the exposure from an unbounded loop is
    unbounded by definition. Rather than invent a number, each finding reports
    the account's observed LLM spend as the scale of what is at risk, and is
    marked `bounded` so it never inflates a headline savings figure.
    """
    findings = []
    for index, issue in enumerate(issues, start=1):
        evidence = list(issue.evidence)
        if monthly_llm_spend > 0:
            evidence.append(
                f"This account currently spends ${monthly_llm_spend:,.2f}/month "
                "on model inference — that is the scale exposed to this defect, "
                "not a saving we are claiming"
            )
        else:
            evidence.append(
                "No model inference spend appears in this CUR yet, so this is a "
                "defect to fix before it costs anything rather than a saving"
            )

        findings.append(
            Finding(
                id=f"{issue.rule_id}-{index:03d}",
                rule_id=issue.rule_id,
                title=issue.title,
                waste_class=WasteClass.INTENT,
                monthly_saving=0.0,
                confidence=Confidence.BOUNDED,
                risk=issue.risk,
                evidence=evidence,
                blast_radius=issue.blast_radius,
                rollback=issue.rollback,
                failure_statement=issue.failure_statement,
                fix=issue.fix,
                lens="AWS Well-Architected",
                best_practice=issue.best_practice,
                code_path=issue.file,
                code_line=issue.line,
                detail={"pattern": issue.detail},
            )
        )
    return findings


def llm_spend(store) -> float:
    """Monthly model-inference spend observed in the CUR."""
    from cloudlens.ingest.cur import LINES

    total = store.scalar(
        f"""
        SELECT SUM(net_amortized_cost) FROM {LINES}
        WHERE lower(product_code) LIKE '%bedrock%'
           OR lower(product_code) LIKE '%sagemaker%'
           OR lower(usage_type) LIKE '%token%'
        """
    )
    periods = store.scalar(
        f"SELECT COUNT(DISTINCT billing_period) FROM {LINES} "
        "WHERE billing_period IS NOT NULL"
    )
    return (total or 0.0) / max(periods or 1, 1)
