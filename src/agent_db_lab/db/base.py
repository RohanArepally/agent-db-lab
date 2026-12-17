"""Pluggable database adapter protocol (ClickHouse first, PostgreSQL next)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from agent_db_lab.models import QueryTelemetry, TableStats


@dataclass(frozen=True)
class QueryExecutionResult:
    """Result returned by ``DatabaseAdapter.execute_query`` to the agent harness."""

    query_id: str
    sql: str
    db_wall_ms: float
    rows_returned: int
    rows_shown: int
    truncated: bool
    formatted_output: str
    raw_rows: list[dict[str, object]]
    error: str | None = None


class DatabaseAdapter(Protocol):
    """Minimal database interface shared by all agent runners and analysis tools."""

    @property
    def engine_name(self) -> str:
        """Short engine name, e.g. ``'clickhouse'`` or ``'postgres'``."""
        ...

    def schema_ddl(self) -> str:
        """Return exact DDL strings for the active variant's tables."""
        ...

    def table_stats(self) -> dict[str, TableStats]:
        """Return static row/byte/granule counts keyed by table name."""
        ...

    def execute_query(
        self,
        sql: str,
        query_id: str,
        max_rows: int = 100,
        max_chars: int = 16_000,
    ) -> QueryExecutionResult:
        """Execute a read-only SQL query and return formatted, truncated results."""
        ...

    def fetch_telemetry(self, query_id: str, sql: str) -> QueryTelemetry:
        """Collect engine-side execution telemetry and index plan for ``query_id``."""
        ...
