"""ClickHouse HTTP adapter, DDL definitions, and ``system.query_log`` telemetry extractor.

Uses ``httpx`` directly against ClickHouse's HTTP interface so we have exact
control over ``query_id``, active database (``bench_raw`` vs ``bench_indexed``),
read-only credentials, and JSON telemetry without heavy driver dependencies.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx

from agent_db_lab.db.base import QueryExecutionResult
from agent_db_lab.models import ExplainIndexSummary, QueryTelemetry, TableStats

VARIANT_DATABASES: dict[str, str] = {
    "raw": "bench_raw",
    "indexed": "bench_indexed",
    "indexed_commented": "bench_indexed",
    "agent_native": "bench_agent_native",
}

INTERESTING_PROFILE_EVENTS: tuple[str, ...] = (
    "SelectedParts",
    "SelectedRanges",
    "SelectedMarks",
    "SelectedRows",
    "SelectedBytes",
    "MarkCacheHits",
    "MarkCacheMisses",
    "UncompressedCacheHits",
    "UncompressedCacheMisses",
    "OSReadBytes",
    "OSReadChars",
    "FileOpen",
    "ReadCompressedBytes",
    "CompressedReadBufferBlocks",
    "TextIndexReadGranules",
    "TextIndexUse",
)


def build_schema_ddls(variant: str) -> list[str]:
    """Return ordered ClickHouse DDL statements to initialize ``bench_raw`` or ``bench_indexed``.

    Both databases expose identical ``logs`` and ``traces`` table names so the
    agent never sees variant hints in table names.
    """
    if variant not in VARIANT_DATABASES:
        raise ValueError(f"Unknown schema variant {variant!r}; expected one of {tuple(VARIANT_DATABASES)}")
    db = VARIANT_DATABASES[variant]

    if variant == "raw":
        return [
            f"CREATE DATABASE IF NOT EXISTS {db}",
            f"""
            CREATE TABLE IF NOT EXISTS {db}.logs (
                timestamp DateTime('UTC'),
                container_name LowCardinality(String),
                message String
            )
            ENGINE = MergeTree()
            ORDER BY timestamp
            """.strip(),
            f"""
            CREATE TABLE IF NOT EXISTS {db}.traces (
                timestamp DateTime('UTC'),
                trace_id String,
                span_id String,
                parent_span_id String,
                service_name LowCardinality(String),
                duration_ms Float64,
                status_code LowCardinality(String),
                method_name LowCardinality(String)
            )
            ENGINE = MergeTree()
            ORDER BY timestamp
            """.strip(),
        ]

    # Production-tuned, unconfounded schema:
    # - toStartOfHour(timestamp) leading key + minmax on timestamp ensures pure time filters
    #   never prune worse than bench_raw while accelerating (container/service, time) queries.
    # - GA text inverted index with lower() preprocessor handles case-insensitive search cleanly.
    # - traces gets bloom_filter on trace_id and set(100) on status_code.
    return [
        f"CREATE DATABASE IF NOT EXISTS {db}",
        f"""
        CREATE TABLE IF NOT EXISTS {db}.logs (
            timestamp DateTime('UTC'),
            container_name LowCardinality(String),
            message String,
            INDEX ts_minmax timestamp TYPE minmax GRANULARITY 1,
            INDEX msg_text message TYPE text(tokenizer = splitByNonAlpha, preprocessor = lower(message)) GRANULARITY 1
        )
        ENGINE = MergeTree()
        ORDER BY (toStartOfHour(timestamp), container_name, timestamp)
        """.strip(),
        f"""
        CREATE TABLE IF NOT EXISTS {db}.traces (
            timestamp DateTime('UTC'),
            trace_id String,
            span_id String,
            parent_span_id String,
            service_name LowCardinality(String),
            duration_ms Float64,
            status_code LowCardinality(String),
            method_name LowCardinality(String),
            INDEX ts_minmax timestamp TYPE minmax GRANULARITY 1,
            INDEX trace_id_bf trace_id TYPE bloom_filter GRANULARITY 1,
            INDEX status_set status_code TYPE set(100) GRANULARITY 1
        )
        ENGINE = MergeTree()
        ORDER BY (toStartOfHour(timestamp), service_name, timestamp)
        """.strip(),
    ]


def parse_explain_indexes(raw_explain: str) -> ExplainIndexSummary:
    """Parse ClickHouse ``EXPLAIN indexes = 1`` text into structured index metrics.

    Handles both single-table and multi-step plans, distinguishing trivial
    ``Condition: true`` (no real pruning) from genuine primary/skip-index pruning.
    """
    primary_key_used = False
    secondary_indexes: list[str] = []
    selected_granules: int | None = None
    total_granules: int | None = None

    current_type: str | None = None
    current_name: str | None = None
    current_condition: str | None = None

    def _flush_block(granules_selected: int | None, granules_total: int | None) -> None:
        nonlocal primary_key_used, selected_granules, total_granules
        if current_type is None:
            return
        pruned = (
            granules_selected is not None
            and granules_total is not None
            and granules_total > 0
            and granules_selected < granules_total
        )
        non_trivial_cond = current_condition is not None and current_condition.strip().lower() not in {"", "true"}

        if current_type == "PrimaryKey":
            if non_trivial_cond or pruned:
                primary_key_used = True
        elif current_type not in {"MinMax", "Partition"} or current_name is not None:
            # Skip/secondary index (Type: Skip / text / bloom_filter / set / minmax)
            label = current_name or current_type
            if label != "<Combined skip indexes>" and (non_trivial_cond or pruned) and label not in secondary_indexes:
                secondary_indexes.append(label)

        if granules_selected is not None and granules_total is not None:
            selected_granules = granules_selected
            total_granules = granules_total if total_granules is None else max(total_granules, granules_total)

    granule_re = re.compile(r"Granules:\s*(\d+)\s*/\s*(\d+)")
    text_idx_direct_re = re.compile(r"ReadFromTextIndex\w*\s*\([^)]*\(([a-zA-Z0-9_]+)\b")
    section_headers = {"PrimaryKey", "Skip", "MinMax", "Partition"}
    for raw_line in raw_explain.splitlines():
        # Strip ClickHouse 26.x tree-drawing characters (e.g. `│` under JoinLazyColumnsStep)
        line = raw_line.lstrip(" \t│├└─").strip()
        direct_match = text_idx_direct_re.search(line)
        if direct_match:
            idx_name = direct_match.group(1)
            if idx_name not in secondary_indexes:
                secondary_indexes.append(idx_name)
            if selected_granules is None:
                selected_granules = 0
            continue
        if line in section_headers:
            current_type = line
            current_name = None
            current_condition = None
        elif line.startswith("Type:"):
            current_type = line.split(":", 1)[1].strip()
            current_name = None
            current_condition = None
        elif line.startswith("Name:"):
            current_name = line.split(":", 1)[1].strip()
        elif line.startswith("Condition:"):
            current_condition = line.split(":", 1)[1].strip()
        elif line.startswith("Granules:"):
            match = granule_re.search(line)
            if match:
                _flush_block(int(match.group(1)), int(match.group(2)))
                current_type = None
                current_name = None
                current_condition = None

    return ExplainIndexSummary(
        raw_explain=raw_explain.strip(),
        primary_key_used=primary_key_used,
        secondary_indexes_used=secondary_indexes,
        selected_granules=selected_granules,
        total_granules=total_granules,
    )


def format_rows_for_agent(
    rows: list[dict[str, Any]],
    total_rows: int,
    max_rows: int,
    max_chars: int,
) -> tuple[str, int, bool]:
    """Render rows into compact, readable TSV-like text capped by ``max_rows`` and ``max_chars``.

    Returns:
        Tuple of ``(formatted_text, rows_shown, was_truncated)``.
    """
    if not rows:
        return "(0 rows returned)", 0, False

    columns = list(rows[0].keys())
    header = " | ".join(columns)
    lines = [header, "-" * min(len(header), 120)]
    char_count = sum(len(line) + 1 for line in lines)

    shown = 0
    truncated = total_rows > max_rows
    for row in rows[:max_rows]:
        formatted_row = " | ".join(_stringify_cell(row.get(col)) for col in columns)
        if shown > 0 and char_count + len(formatted_row) + 1 > max_chars:
            truncated = True
            break
        if len(formatted_row) > max_chars:
            formatted_row = formatted_row[: max_chars - 3] + "..."
            truncated = True
        lines.append(formatted_row)
        char_count += len(formatted_row) + 1
        shown += 1

    if truncated:
        lines.append(f"\n[truncated: showing {shown} of {total_rows} rows]")
    else:
        lines.append(f"\n({total_rows} rows)")
    return "\n".join(lines), shown, truncated


def _stringify_cell(value: Any) -> str:
    """Flatten cell values onto one line for clean tabular display."""
    if value is None:
        return "NULL"
    text = str(value).replace("\r", " ").replace("\n", "\\n")
    return text


@dataclass(frozen=True)
class LoggedQueryEntry:
    """One executed statement scraped from ClickHouse ``system.query_log``."""

    query_id: str
    query: str
    event_time_microseconds: str
    telemetry: QueryTelemetry


@dataclass(frozen=True)
class ClickHouseConfig:
    """Connection settings for one ClickHouse HTTP endpoint and variant database."""

    url: str = "http://127.0.0.1:8123"
    schema_variant: str = "raw"
    database_override: str | None = None
    agent_user: str = "agent_ro"
    agent_password: str = ""
    admin_user: str = "default"
    admin_password: str = ""
    timeout_seconds: float = 35.0

    @property
    def database(self) -> str:
        """ClickHouse database name for the configured schema variant (or explicit override)."""
        if self.database_override:
            return self.database_override
        return VARIANT_DATABASES[self.schema_variant]


class ClickHouseAdapter:
    """ClickHouse implementation of ``DatabaseAdapter`` with full ``system.query_log`` telemetry."""

    def __init__(self, config: ClickHouseConfig) -> None:
        self._config = config
        self._client = httpx.Client(base_url=config.url, timeout=config.timeout_seconds)

    @property
    def engine_name(self) -> str:
        """Return ``'clickhouse'``."""
        return "clickhouse"

    def close(self) -> None:
        """Close the underlying HTTP connection pool."""
        self._client.close()

    def _post_sql(
        self,
        sql: str,
        *,
        user: str,
        password: str,
        database: str | None = None,
        query_id: str | None = None,
        extra_params: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Send a raw SQL statement to ClickHouse over HTTP."""
        params: dict[str, str] = {}
        if database is not None:
            params["database"] = database
        if query_id is not None:
            params["query_id"] = query_id
        if extra_params:
            params.update(extra_params)

        headers = {"X-ClickHouse-User": user}
        if password:
            headers["X-ClickHouse-Key"] = password

        return self._client.post("/", params=params, headers=headers, content=sql.encode("utf-8"))

    def schema_ddl(self) -> str:
        """Return exact ``SHOW CREATE TABLE`` DDL for ``logs`` and ``traces`` in the active DB.

        Database prefixes (``bench_raw.`` / ``bench_indexed.``) are stripped so the
        table DDL never leaks which variant the agent is running against.
        """
        db = self._config.database
        ddls: list[str] = []
        for table in ("logs", "traces"):
            resp = self._post_sql(
                f"SHOW CREATE TABLE {db}.{table}",
                user=self._config.admin_user,
                password=self._config.admin_password,
            )
            resp.raise_for_status()
            ddl = resp.text.strip().replace(f"{db}.", "")
            # ClickHouse escapes newlines as \n in default TabSeparated output
            ddl = ddl.replace("\\n", "\n")
            ddls.append(ddl)
        return "\n\n".join(ddls)

    def table_stats(self) -> dict[str, TableStats]:
        """Fetch active part sizes, row counts, and granule totals from ``system.parts``."""
        db = self._config.database
        sql = f"""
        SELECT
            table,
            toInt64(sum(rows)) AS total_rows,
            toInt64(sum(bytes_on_disk)) AS total_bytes_on_disk,
            toInt64(sum(data_uncompressed_bytes)) AS total_uncompressed_bytes,
            toInt64(sum(marks)) AS total_granules
        FROM system.parts
        WHERE database = '{db}' AND active = 1 AND table IN ('logs', 'traces', 'traces_1m', 'logs_1m_templates')
        GROUP BY table
        FORMAT JSONEachRow
        """
        resp = self._post_sql(sql, user=self._config.admin_user, password=self._config.admin_password)
        resp.raise_for_status()

        stats: dict[str, TableStats] = {}
        for line in resp.text.splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            table_name = str(row["table"])
            stats[table_name] = TableStats(
                database=db,
                table=table_name,
                total_rows=int(row["total_rows"]),
                total_bytes_on_disk=int(row["total_bytes_on_disk"]),
                total_uncompressed_bytes=int(row["total_uncompressed_bytes"]),
                total_granules=int(row["total_granules"]),
            )
        return stats

    def execute_query(
        self,
        sql: str,
        query_id: str,
        max_rows: int = 100,
        max_chars: int = 16_000,
    ) -> QueryExecutionResult:
        """Execute an agent-issued read-only SQL query and format bounded results."""
        cleaned_sql = sql.strip().rstrip(";")
        start = time.perf_counter()
        try:
            resp = self._post_sql(
                cleaned_sql,
                user=self._config.agent_user,
                password=self._config.agent_password,
                database=self._config.database,
                query_id=query_id,
                extra_params={
                    "default_format": "JSON",
                },
            )
            wall_ms = (time.perf_counter() - start) * 1000.0
        except httpx.HTTPError as exc:
            wall_ms = (time.perf_counter() - start) * 1000.0
            return QueryExecutionResult(
                query_id=query_id,
                sql=sql,
                db_wall_ms=wall_ms,
                rows_returned=0,
                rows_shown=0,
                truncated=False,
                formatted_output=f"SQL execution error: {exc}",
                raw_rows=[],
                error=str(exc),
            )

        if resp.status_code != 200:
            err_msg = resp.text.strip()[:2000]
            return QueryExecutionResult(
                query_id=query_id,
                sql=sql,
                db_wall_ms=wall_ms,
                rows_returned=0,
                rows_shown=0,
                truncated=False,
                formatted_output=f"ClickHouse error (HTTP {resp.status_code}):\n{err_msg}",
                raw_rows=[],
                error=err_msg,
            )

        # Some commands (e.g. SHOW TABLES) or JSON responses parse cleanly via JSON format
        try:
            payload = resp.json()
            rows: list[dict[str, Any]] = list(payload.get("data", []))
            total_rows = int(payload.get("rows", len(rows)))
            formatted, rows_shown, truncated = format_rows_for_agent(rows, total_rows, max_rows, max_chars)
        except json.JSONDecodeError:
            text_out = resp.text.strip()
            truncated = len(text_out) > max_chars
            formatted = text_out[:max_chars] + ("\n[truncated]" if truncated else "")
            rows = []
            total_rows = len(text_out.splitlines()) if text_out else 0
            rows_shown = total_rows

        return QueryExecutionResult(
            query_id=query_id,
            sql=sql,
            db_wall_ms=wall_ms,
            rows_returned=total_rows,
            rows_shown=rows_shown,
            truncated=truncated,
            formatted_output=formatted,
            raw_rows=rows[:max_rows],
            error=None,
        )

    def _parse_query_log_row(self, row: dict[str, Any]) -> QueryTelemetry:
        """Build a ``QueryTelemetry`` object from one ``system.query_log`` JSONEachRow."""
        raw_events = row.get("ProfileEvents") or {}
        filtered_events = {key: int(raw_events[key]) for key in INTERESTING_PROFILE_EVENTS if key in raw_events}
        exception_str = str(row.get("exception") or "").strip() or None
        return QueryTelemetry(
            query_duration_ms=float(row.get("query_duration_ms", 0.0)),
            read_rows=int(row.get("read_rows", 0)),
            read_bytes=int(row.get("read_bytes", 0)),
            result_rows=int(row.get("result_rows", 0)),
            memory_usage_bytes=int(row.get("memory_usage", 0)),
            exception=exception_str,
            profile_events=filtered_events,
            explain=None,
        )

    def explain_query(self, sql: str) -> ExplainIndexSummary | None:
        """Run ``EXPLAIN indexes = 1`` via ``admin_user`` for a ``SELECT``/``WITH`` statement."""
        cleaned_sql = sql.strip().rstrip(";")
        if not re.match(r"^(SELECT|WITH)\b", cleaned_sql, re.IGNORECASE):
            return None
        # Run EXPLAIN via admin_user so log_queries=0 is allowed (readonly=1 blocks URL settings)
        explain_resp = self._post_sql(
            f"EXPLAIN indexes = 1 {cleaned_sql}",
            user=self._config.admin_user,
            password=self._config.admin_password,
            database=self._config.database,
            extra_params={"log_queries": "0"},
        )
        if explain_resp.status_code != 200:
            return None
        return parse_explain_indexes(explain_resp.text)

    def fetch_telemetry(self, query_id: str, sql: str) -> QueryTelemetry:
        """Flush ``system.query_log``, fetch exact execution counters, and run ``EXPLAIN indexes = 1``."""
        return self.fetch_telemetry_batch([(query_id, sql)]).get(query_id, QueryTelemetry())

    def fetch_telemetry_batch(self, query_specs: list[tuple[str, str]]) -> dict[str, QueryTelemetry]:
        """Flush ``system.query_log`` once and collect telemetry + ``EXPLAIN`` for a batch of queries."""
        if not query_specs:
            return {}
        self._post_sql(
            "SYSTEM FLUSH LOGS",
            user=self._config.admin_user,
            password=self._config.admin_password,
        )

        quoted_ids = ", ".join("'" + qid.replace("'", "''") + "'" for qid, _ in query_specs)
        log_sql = f"""
        SELECT
            query_id,
            query_duration_ms,
            read_rows,
            read_bytes,
            result_rows,
            memory_usage,
            exception,
            ProfileEvents
        FROM system.query_log
        WHERE query_id IN ({quoted_ids})
          AND type IN ('QueryFinish', 'ExceptionWhileProcessing', 'ExceptionBeforeStart')
        ORDER BY event_time_microseconds DESC
        FORMAT JSONEachRow
        """
        by_id: dict[str, QueryTelemetry] = {}
        resp = self._post_sql(log_sql, user=self._config.admin_user, password=self._config.admin_password)
        if resp.status_code == 200 and resp.text.strip():
            for line in resp.text.splitlines():
                if not line.strip():
                    continue
                row = json.loads(line)
                qid = str(row.get("query_id", ""))
                if qid and qid not in by_id:
                    by_id[qid] = self._parse_query_log_row(row)

        results: dict[str, QueryTelemetry] = {}
        for qid, sql in query_specs:
            tel = by_id.get(qid, QueryTelemetry())
            tel.explain = self.explain_query(sql)
            results[qid] = tel
        return results

    def scrape_user_query_log(self, user: str) -> list[LoggedQueryEntry]:
        """Flush ``system.query_log`` once and return all queries executed by ``user`` in chronological order."""
        self._post_sql(
            "SYSTEM FLUSH LOGS",
            user=self._config.admin_user,
            password=self._config.admin_password,
        )
        safe_user = user.replace("'", "''")
        log_sql = f"""
        SELECT
            query_id,
            query,
            toString(event_time_microseconds) AS event_time_microseconds,
            query_duration_ms,
            read_rows,
            read_bytes,
            result_rows,
            memory_usage,
            exception,
            ProfileEvents
        FROM system.query_log
        WHERE user = '{safe_user}'
          AND is_initial_query = 1
          AND type IN ('QueryFinish', 'ExceptionWhileProcessing', 'ExceptionBeforeStart')
        ORDER BY event_time_microseconds ASC
        FORMAT JSONEachRow
        """
        resp = self._post_sql(log_sql, user=self._config.admin_user, password=self._config.admin_password)
        if resp.status_code != 200 or not resp.text.strip():
            return []

        entries: list[LoggedQueryEntry] = []
        for line in resp.text.splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            entries.append(
                LoggedQueryEntry(
                    query_id=str(row.get("query_id", "")),
                    query=str(row.get("query", "")),
                    event_time_microseconds=str(row.get("event_time_microseconds", "")),
                    telemetry=self._parse_query_log_row(row),
                )
            )
        return entries
