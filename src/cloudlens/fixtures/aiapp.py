"""A synthetic AI application with planted cost defects.

Half the files are deliberately *correct*. An analyzer that only ever sees
broken code will happily flag working code too, and a tool that cries wolf on
a safe agent loop gets uninstalled faster than one that misses a finding.
"""

from __future__ import annotations

from pathlib import Path

# --- the defective service -------------------------------------------

AGENT_PY = '''\
"""Order support agent."""

import anthropic

client = anthropic.Anthropic()
MODEL = "claude-opus-4-20250514"


def run_agent(question):
    """Plan, act, reflect — until it decides it is finished."""
    history = [{"role": "user", "content": question}]
    while True:
        response = client.messages.create(
            model=MODEL,
            messages=history,
        )
        if response.stop_reason == "end_turn":
            return response
        history.append({"role": "assistant", "content": response.content})
'''

RAG_PY = '''\
"""Retrieval for the support agent."""

import anthropic

client = anthropic.Anthropic()


def answer(question, store):
    documents = store.similarity_search(question)
    context = "\\n".join(d.page_content for d in documents)
    return client.messages.create(
        model="claude-opus-4-20250514",
        max_tokens=1024,
        messages=[{"role": "user", "content": f"{context}\\n\\n{question}"}],
    )
'''

# --- the correct service, which must produce no findings -------------

SAFE_PY = '''\
"""Classification service — deliberately correct."""

import anthropic

client = anthropic.Anthropic()

CHEAP_MODEL = "claude-haiku-4-5-20251001"
MAX_TURNS = 8


def classify(text, store):
    # Retrieval is bounded.
    documents = store.similarity_search(text, k=4)

    # Output is capped.
    return client.messages.create(
        model=CHEAP_MODEL,
        max_tokens=256,
        messages=[{"role": "user", "content": text}],
    )


def converse(question):
    """A loop with a real ceiling."""
    turns = 0
    history = [{"role": "user", "content": question}]
    while True:
        turns += 1
        if turns > MAX_TURNS:
            raise RuntimeError("agent did not converge")
        response = client.messages.create(
            model=CHEAP_MODEL,
            max_tokens=512,
            messages=history,
        )
        if response.stop_reason == "end_turn":
            return response
        history.append({"role": "assistant", "content": response.content})
'''

# Not Python, and not parseable as Python — must be skipped silently.
NOT_PYTHON = "SELECT 1;\n"


def generate(root: str | Path) -> Path:
    """Write the fixture app. Returns its root."""
    root = Path(root)
    (root / "services").mkdir(parents=True, exist_ok=True)

    (root / "services" / "agent.py").write_text(AGENT_PY)
    (root / "services" / "rag.py").write_text(RAG_PY)
    (root / "services" / "classify.py").write_text(SAFE_PY)
    (root / "services" / "schema.sql").write_text(NOT_PYTHON)

    # A vendored dependency, which must never be scanned.
    vendored = root / ".venv" / "lib" / "site-packages" / "somelib"
    vendored.mkdir(parents=True, exist_ok=True)
    (vendored / "client.py").write_text(AGENT_PY)

    return root
