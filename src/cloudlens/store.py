"""Local DuckDB store.

Everything is processed on the user's own machine. No ingestion pipeline, no
egress, no warehouse to fund — this is a deliberate design property, not an
implementation detail (see DESIGN.md 2.3).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb


class Store:
    """Thin DuckDB wrapper. Reads CUR straight off parquet/csv, in place."""

    def __init__(self, path: str | Path | None = None):
        # ":memory:" by default — nothing touches disk unless asked.
        self.path = str(path) if path else ":memory:"
        self.con = duckdb.connect(self.path)
        self.con.execute("SET enable_progress_bar = false")

    def sql(self, query: str, params: list[Any] | None = None):
        return self.con.execute(query, params or [])

    def rows(self, query: str, params: list[Any] | None = None) -> list[tuple]:
        return self.sql(query, params).fetchall()

    def one(self, query: str, params: list[Any] | None = None) -> tuple | None:
        return self.sql(query, params).fetchone()

    def scalar(self, query: str, params: list[Any] | None = None) -> Any:
        row = self.one(query, params)
        return row[0] if row else None

    def columns(self, table: str) -> list[str]:
        return [r[1] for r in self.rows(f"PRAGMA table_info('{table}')")]

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
