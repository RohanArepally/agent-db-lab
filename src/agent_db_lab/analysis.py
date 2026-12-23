"""Pure analytical functions that tag agent query patterns and derive scale-invariant metrics.

Everything in this module operates purely on in-memory dataclasses with zero I/O,
making every heuristic transparent and straightforward to unit-test.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from agent_db_lab.models import QueryRecord, RunTrace, TableStats

# 50 TB raw logs compressed ~16x in ClickHouse MergeTree ≈ 3,000 GB compressed table size
ASSUMED_50TB_COMPRESSED_GB = 3000.0

UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
HEX_ID_RE = re.compile(r"\b(?:0x)?[0-9a-f]{12,}\b", re.IGNORECASE)
IPV4_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
ISO_TS_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})\b")
NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?\b")

EXPLICIT_TOKEN_FN_RE = re.compile(
    r"\b(hasToken|hasTokenCaseInsensitive|hasAnyTokens|hasAllTokens|hasTokenOrNull)\s*\(",
    re.IGNORECASE,
)
LIKE_ILIKE_RE = re.compile(
    r"\b(ILIKE|LIKE)\b|\b(position|positionCaseInsensitive|multiSearchAny|multiSearchAnyCaseInsensitive)\s*\(",
    re.IGNORECASE,
)
REGEX_MATCH_RE = re.compile(r"\b(match|extract|extractAll)\s*\(|\bREGEXP\b|\bRLIKE\b", re.IGNORECASE)


def detect_target_table(sql: str) -> str | None:
    """Identify whether a SQL query targets ``logs``, ``traces``, ``both``, or ``system``."""
    stripped = sql.strip()
    if stripped.upper().startswith("MCP:"):
        return "system"
    lowered = stripped.lower()
    if "system." in lowered:
        return "system"
    has_logs_1m = bool(re.search(r"\b(?:from|join|describe|table)\s+(?:[a-z0-9_]+\.)?logs_1m_templates\b", lowered))
    has_logs = bool(re.search(r"\b(?:from|join|describe|table)\s+(?:[a-z0-9_]+\.)?logs\b", lowered))
    has_traces_1m = bool(re.search(r"\b(?:from|join|describe|table)\s+(?:[a-z0-9_]+\.)?traces_1m\b", lowered))
    has_traces = bool(re.search(r"\b(?:from|join|describe|table)\s+(?:[a-z0-9_]+\.)?traces\b", lowered))
    if (has_logs or has_logs_1m) and (has_traces or has_traces_1m):
        return "both"
    if has_logs:
        return "logs"
    if has_logs_1m:
        return "logs_1m_templates"
    if has_traces_1m and not has_traces:
        return "traces_1m"
    if has_traces:
        return "traces"
    return None


def classify_text_predicate(sql: str) -> str:
    """Classify how the SQL query performs text matching (if at all)."""
    if EXPLICIT_TOKEN_FN_RE.search(sql):
        return "explicit_token_fn"
    if REGEX_MATCH_RE.search(sql):
        return "regex_match"
    if LIKE_ILIKE_RE.search(sql):
        return "like_ilike"
    return "none"


def classify_query_intent(sql: str) -> str:
    """Tag a SQL query with a coarse SRE investigative intent."""
    stripped = sql.strip()
    lowered = stripped.lower()

    if lowered.startswith("mcp:"):
        return "schema_probe"
    if re.match(r"^(show|describe|desc|explain)\b", lowered):
        return "schema_probe"
    if "system." in lowered or "information_schema" in lowered:
        return "schema_probe"

    limit_match = re.search(r"\blimit\s+(\d+)\b", lowered)
    if limit_match and int(limit_match.group(1)) <= 10 and "where" not in lowered and "group by" not in lowered:
        return "schema_probe"

    if re.search(r"\btrace_id\b", lowered) and ("=" in lowered or " in " in lowered):
        return "trace_lookup"
    if re.search(r"\bgroup\s+by\b", lowered):
        return "aggregation"
    if classify_text_predicate(sql) != "none":
        return "broad_text_search"
    if re.search(r"\border\s+by\s+timestamp\b", lowered) and "where" in lowered:
        return "context_window"
    return "other"


def extract_time_window_bounds(sql: str) -> tuple[int | None, int | None]:
    """Extract earliest and latest ISO UTC timestamp literals from ``sql`` (Unix seconds)."""
    matches = ISO_TS_RE.findall(sql)
    if not matches:
        return None, None
    epochs: list[int] = []
    for raw in matches:
        normalized = raw.replace(" ", "T")
        try:
            dt = datetime.fromisoformat(normalized).replace(tzinfo=UTC)
            epochs.append(int(dt.timestamp()))
        except ValueError:
            continue
    if not epochs:
        return None, None
    if len(epochs) == 1:
        return epochs[0], epochs[0]
    return min(epochs), max(epochs)


def windows_overlap(
    prev_window: tuple[int | None, int | None],
    curr_window: tuple[int | None, int | None],
) -> bool:
    """Return True when two extracted time windows intersect (or both are unbounded)."""
    p_start, p_end = prev_window
    c_start, c_end = curr_window
    if p_start is None or p_end is None or c_start is None or c_end is None:
        return False
    return max(p_start, c_start) <= min(p_end, c_end)


def normalize_log_line(line: str) -> str:
    """Collapse variable IDs, timestamps, IPs, and numbers into template placeholders."""
    text = UUID_RE.sub("<UUID>", line)
    text = ISO_TS_RE.sub("<TS>", text)
    text = IPV4_RE.sub("<IP>", text)
    text = HEX_ID_RE.sub("<HEX>", text)
    text = NUMBER_RE.sub("<N>", text)
    return text.strip()


def compute_unique_template_ratio(result_preview: str, rows_shown: int) -> tuple[int | None, float | None]:
    """Estimate unique template count and uniqueness ratio of rows returned to the agent."""
    if rows_shown <= 0 or not result_preview.strip():
        return None, None

    lines = result_preview.splitlines()
    # Skip tabular header + separator line + trailing summary footer
    body_lines: list[str] = []
    for idx, line in enumerate(lines):
        if idx < 2 and (" | " in line or set(line.strip()) <= {"-"}):
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("[truncated:") or re.match(r"^\(\d+ rows\)$", stripped):
            continue
        body_lines.append(stripped)

    if not body_lines:
        return None, None

    templates = {normalize_log_line(line) for line in body_lines}
    unique_count = len(templates)
    ratio = unique_count / len(body_lines)
    return unique_count, round(ratio, 4)


def _reference_table_stats(target_table: str | None, table_stats: dict[str, TableStats]) -> TableStats | None:
    """Pick the relevant ``TableStats`` entry for computing ``scan_fraction``."""
    if target_table in table_stats:
        return table_stats[target_table]
    if target_table == "both" and "logs" in table_stats:
        return table_stats["logs"]
    return None


def annotate_run_trace(trace: RunTrace) -> RunTrace:
    """Populate derived pattern signals and diagnostic flags across every query in ``trace``."""
    # Track extracted time windows per table across earlier turns so alternating
    # logs <-> traces queries or parallel batches still detect cross-turn re-scans.
    prior_windows_by_table: dict[str, list[tuple[int, tuple[int, int]]]] = {}

    for query in trace.all_queries():
        _annotate_single_query(query, trace.table_stats, prior_windows_by_table)
        curr_start, curr_end = extract_time_window_bounds(query.sql)
        if (
            query.target_table in {"logs", "logs_1m_templates", "traces", "traces_1m", "both"}
            and query.error is None
            and curr_start is not None
            and curr_end is not None
        ):
            prior_windows_by_table.setdefault(query.target_table, []).append((query.turn_idx, (curr_start, curr_end)))

    return trace


def _annotate_single_query(
    query: QueryRecord,
    table_stats: dict[str, TableStats],
    prior_windows_by_table: dict[str, list[tuple[int, tuple[int, int]]]],
) -> None:
    """Compute derived metrics and diagnostic flags for one ``QueryRecord`` in place."""
    query.target_table = detect_target_table(query.sql)
    query.text_predicate_style = classify_text_predicate(query.sql)
    query.query_intent = classify_query_intent(query.sql)

    stats = _reference_table_stats(query.target_table, table_stats)
    explain = query.telemetry.explain

    if explain is not None and explain.selected_granules is not None and explain.total_granules:
        query.granule_selectivity = round(explain.selected_granules / explain.total_granules, 6)

    if stats is not None and stats.total_uncompressed_bytes > 0 and query.telemetry.read_bytes > 0:
        query.scan_fraction = round(
            min(query.telemetry.read_bytes / stats.total_uncompressed_bytes, 1.0),
            6,
        )
    elif query.granule_selectivity is not None:
        query.scan_fraction = query.granule_selectivity

    projection_basis = query.granule_selectivity if query.granule_selectivity is not None else query.scan_fraction
    if projection_basis is not None:
        query.projected_50tb_cold_scan_gb = round(projection_basis * ASSUMED_50TB_COMPRESSED_GB, 2)

    unique_count, unique_ratio = compute_unique_template_ratio(query.result_preview, query.rows_shown)
    query.unique_template_count = unique_count
    query.unique_template_ratio = unique_ratio

    curr_window = extract_time_window_bounds(query.sql)
    prior_entries = prior_windows_by_table.get(query.target_table or "", [])
    query.window_overlap_prev = any(
        prev_turn < query.turn_idx and windows_overlap(prev_win, curr_window) for prev_turn, prev_win in prior_entries
    )

    flags: list[str] = [f for f in query.flags if f.startswith("PRIMITIVE:")]
    if query.batch_size > 1:
        flags.append("PARALLEL")
    if query.error is not None:
        flags.append("SQL_ERROR")
    elif query.rows_returned == 0 and query.query_intent != "schema_probe":
        flags.append("ZERO_ROWS")

    if query.window_overlap_prev:
        flags.append("RE_SCAN")

    # Only flag duplicate log floods on raw row fetches; GROUP BY time-series tables
    # naturally normalize every bucket row to `<TS> | <N> | <N>`.
    if (
        query.query_intent not in {"aggregation", "schema_probe"}
        and query.rows_shown >= 10
        and unique_ratio is not None
        and unique_ratio < 0.25
    ):
        flags.append("DUPE_FLOOD")

    if query.query_intent != "schema_probe" and query.error is None:
        # Guard against LIMIT short-circuiting: EXPLAIN can report 100% planned granules
        # on `SELECT * FROM logs LIMIT 50` even when ClickHouse stops after reading 1 granule.
        runtime_row_fraction = (
            query.telemetry.read_rows / stats.total_rows
            if (stats is not None and stats.total_rows > 0 and query.telemetry.read_rows > 0)
            else None
        )
        not_short_circuited = (runtime_row_fraction is None or runtime_row_fraction >= 0.20) and (
            query.scan_fraction is None or query.scan_fraction >= 0.20
        )
        if not_short_circuited and (
            (query.granule_selectivity is not None and query.granule_selectivity >= 0.90)
            or (query.scan_fraction is not None and query.scan_fraction >= 0.80)
        ):
            flags.append("FULL_SCAN")

        if explain is not None:
            sec = set(explain.secondary_indexes_used)
            used_text_idx = "msg_text" in sec or "msg_text_lower" in sec
            if used_text_idx and LIKE_ILIKE_RE.search(query.sql):
                flags.append("LIKE_RESCUED")
            if query.text_predicate_style in {"like_ilike", "regex_match", "explicit_token_fn"} and not used_text_idx:
                if query.granule_selectivity is None or query.granule_selectivity >= 0.25:
                    flags.append("INDEX_MISS")
            elif query.query_intent == "trace_lookup" and "trace_id_bf" not in sec and not explain.primary_key_used:
                flags.append("INDEX_MISS")

    query.flags = flags
