"""Export consolidated ``traces.parquet``, single-file ``report.html``, and hosted GitHub Pages trace viewer.

Provides:
- ``format_sql``: deterministic, string- and parenthesis-aware ClickHouse SQL pretty-printer.
- ``describe_query``: plain-English one-line captions matching the blog Appendix style.
- ``estimate_run_cost_usd``: token cost estimator for ``gpt-6.2-sol`` runs.
- ``build_html_report``: self-contained single-file HTML trace viewer for local inspection.
- ``build_static_site``: lazy-loaded static site (``index.html`` + ``data/manifest.json`` +
  per-run JSON + DuckDB-ready Parquet) suitable for GitHub Pages.
"""

from __future__ import annotations

import json
import re
import shutil
import statistics
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from agent_db_lab.grading import GradeResult, grade_strict, summarize_pass_metrics
from agent_db_lab.models import QueryRecord, RunTrace
from agent_db_lab.viewer_html import VIEWER_HTML_TEMPLATE

# USD per 1M tokens (uncached input, cached input, output) used across the benchmark scorecard.
UNCACHED_INPUT_USD_PER_M = 2.00
CACHED_INPUT_USD_PER_M = 0.10
OUTPUT_USD_PER_M = 10.00

DEFAULT_PUBLISHED_EXPERIMENTS: tuple[str, ...] = (
    "experiment_baseline_512mb",
    "experiment_comment_only_512mb",
    "experiment_rollups_and_comments_512mb",
    "experiment_primitives_512mb",
)

DEFAULT_FEATURED_RUN_ID = "inc_048_agent_native_neutral_mcp_s0_bb5761"


@dataclass(frozen=True)
class SetupDisplayMeta:
    """Display metadata for one benchmark experiment arm."""

    key: str
    title: str
    order: int


KNOWN_SETUP_META: dict[str, SetupDisplayMeta] = {
    "experiment_baseline_512mb": SetupDisplayMeta("baseline", "#1 · SQL + Raw Tables", 0),
    "experiment_comment_only_512mb": SetupDisplayMeta("comment_only", "#2 · + COMMENT Metadata", 1),
    "experiment_rollups_and_comments_512mb": SetupDisplayMeta("rollups_and_comments", "#3 · + 1m Rollups", 2),
    "experiment_primitives_512mb": SetupDisplayMeta("primitives", "#4 · + Custom MCP Tools", 3),
}

_MAJOR_CLAUSES: tuple[str, ...] = (
    "UNION ALL",
    "LEFT OUTER JOIN",
    "RIGHT OUTER JOIN",
    "FULL OUTER JOIN",
    "LEFT JOIN",
    "RIGHT JOIN",
    "INNER JOIN",
    "CROSS JOIN",
    "GLOBAL JOIN",
    "GROUP BY",
    "ORDER BY",
    "PREWHERE",
    "SETTINGS",
    "SELECT",
    "HAVING",
    "WHERE",
    "LIMIT",
    "OFFSET",
    "FROM",
    "JOIN",
    "WITH",
    "UNION",
)

_CLAUSE_PATTERN = re.compile(
    r"\b(" + "|".join(re.escape(c).replace(r"\ ", r"\s+") for c in _MAJOR_CLAUSES) + r")\b",
    re.IGNORECASE,
)


def _setup_meta_for(experiment_name: str, fallback_order: int = 99) -> SetupDisplayMeta:
    """Resolve clean display metadata for ``experiment_name``."""
    if experiment_name in KNOWN_SETUP_META:
        return KNOWN_SETUP_META[experiment_name]
    return SetupDisplayMeta(experiment_name, experiment_name, fallback_order)


def estimate_run_cost_usd(trace: RunTrace) -> float:
    """Compute estimated LLM inference cost in USD from per-turn token counts."""
    uncached = sum(max(0, t.input_tokens - t.cached_input_tokens) for t in trace.turns)
    cached = sum(max(0, t.cached_input_tokens) for t in trace.turns)
    output = sum(max(0, t.output_tokens) for t in trace.turns)
    cost = (
        uncached * UNCACHED_INPUT_USD_PER_M + cached * CACHED_INPUT_USD_PER_M + output * OUTPUT_USD_PER_M
    ) / 1_000_000.0
    return round(cost, 4)


def _tokenize_sql_top_level(sql: str) -> list[tuple[int, int, str]]:
    """Return ``(start, end, kind)`` spans distinguishing strings, identifiers, and normal code."""
    spans: list[tuple[int, int, str]] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch in {"'", "`", '"'}:
            quote = ch
            j = i + 1
            while j < n:
                if sql[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if sql[j] == quote:
                    if j + 1 < n and sql[j + 1] == quote:
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            spans.append((i, j, "literal"))
            i = j
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            j = sql.find("\n", i)
            j = n if j == -1 else j
            spans.append((i, j, "comment"))
            i = j
            continue
        j = i + 1
        while j < n and sql[j] not in {"'", "`", '"'} and not (sql[j] == "-" and j + 1 < n and sql[j + 1] == "-"):
            j += 1
        spans.append((i, j, "code"))
        i = j
    return spans


def _normalize_sql_whitespace(sql: str) -> str:
    """Collapse newlines/tabs outside string literals and comments to single spaces."""
    parts: list[str] = []
    for start, end, kind in _tokenize_sql_top_level(sql.strip()):
        chunk = sql[start:end]
        if kind == "code":
            chunk = re.sub(r"\s+", " ", chunk)
        parts.append(chunk)
    cleaned = "".join(parts).strip().rstrip(";").strip()
    return cleaned


def _split_top_level_commas(expr: str) -> list[str]:
    """Split ``expr`` on commas at parenthesis depth 0 outside string literals."""
    items: list[str] = []
    depth = 0
    buf_start = 0
    for start, end, kind in _tokenize_sql_top_level(expr):
        if kind != "code":
            continue
        for idx in range(start, end):
            ch = expr[idx]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                piece = expr[buf_start:idx].strip()
                if piece:
                    items.append(piece)
                buf_start = idx + 1
    tail = expr[buf_start:].strip()
    if tail:
        items.append(tail)
    return items


def _split_logical_conjuncts(expr: str, *, target_depth: int = 0) -> list[tuple[str, str]]:
    """Split a boolean expression into ``[(op, term), ...]`` at ``target_depth``."""
    parts: list[tuple[str, str]] = []
    depth = 0
    last_op = ""
    buf_start = 0
    spans = _tokenize_sql_top_level(expr)
    for start, end, kind in spans:
        if kind != "code":
            continue
        chunk = expr[start:end]
        # Walk character-by-character so paren depth is exact before checking AND/OR
        idx = 0
        while idx < len(chunk):
            ch = chunk[idx]
            if ch == "(":
                depth += 1
                idx += 1
                continue
            if ch == ")":
                depth = max(0, depth - 1)
                idx += 1
                continue
            if depth == target_depth:
                m = re.match(r"(?<![A-Za-z0-9_])(AND|OR)(?![A-Za-z0-9_])", chunk[idx:], re.IGNORECASE)
                # Ensure preceded by whitespace or punctuation (not an identifier)
                abs_pos = start + idx
                prev_ok = abs_pos == 0 or not re.match(r"[A-Za-z0-9_]", expr[abs_pos - 1])
                if m and prev_ok:
                    term = expr[buf_start:abs_pos].strip()
                    if term:
                        parts.append((last_op, term))
                    last_op = m.group(1).upper()
                    buf_start = abs_pos + len(m.group(1))
                    idx += len(m.group(1))
                    continue
            idx += 1
    tail = expr[buf_start:].strip()
    if tail:
        parts.append((last_op, tail))
    return parts


def _wrap_select_items(items: list[str], *, max_line: int = 76) -> list[str]:
    """Pack short SELECT expressions cleanly and give complex expressions their own lines."""
    if not items:
        return []
    joined = ", ".join(items)
    if len(joined) <= max_line and len(items) <= 4:
        return [f"SELECT {joined}"]

    lines: list[str] = []
    first_line = "SELECT "
    cur = first_line
    for idx, item in enumerate(items):
        is_last = idx == len(items) - 1
        suffix = "" if is_last else ","
        token = f"{item}{suffix}"
        is_complex = len(item) > 38 or item.count("(") >= 2
        if idx == 0:
            if len(cur) + len(token) <= max_line + 8:
                cur += token
            else:
                lines.append("SELECT")
                cur = f"  {token}"
        elif not is_complex and cur != first_line and len(cur) + 1 + len(token) <= max_line:
            cur += f" {token}"
        else:
            lines.append(cur)
            cur = f"  {token}"
    if cur:
        lines.append(cur)
    return lines


def _format_where_body(keyword: str, body: str) -> list[str]:
    """Format a WHERE / PREWHERE / HAVING clause with clean indented AND/OR lines."""
    conjuncts = _split_logical_conjuncts(body, target_depth=0)
    if len(body) <= 68 or (len(conjuncts) <= 1 and len(body) <= 84):
        return [f"{keyword} {body}"]

    lines: list[str] = []
    # Pair timestamp >= ... AND timestamp < ... on the first line when compact
    idx = 0
    while idx < len(conjuncts):
        op, term = conjuncts[idx]
        if (
            idx == 0
            and len(conjuncts) > 1
            and conjuncts[1][0] == "AND"
            and len(f"{keyword} {term} AND {conjuncts[1][1]}") <= 82
            and re.search(r"\b(timestamp|minute)\b", term, re.IGNORECASE)
            and re.search(r"\b(timestamp|minute)\b", conjuncts[1][1], re.IGNORECASE)
        ):
            lines.append(f"{keyword} {term} AND {conjuncts[1][1]}")
            idx += 2
            continue

        prefix = f"{keyword} " if idx == 0 else f"  {op} "
        # If this conjunct is a long parenthesized OR group, expand one level neatly
        if len(prefix) + len(term) > 84 and term.startswith("(") and term.endswith(")"):
            inner = term[1:-1].strip()
            inner_parts = _split_logical_conjuncts(inner, target_depth=0)
            if len(inner_parts) >= 2:
                indent = " " * (len(prefix) + 1)
                for j, (iop, iterm) in enumerate(inner_parts):
                    if j == 0:
                        lines.append(f"{prefix}({iterm}")
                    elif j == len(inner_parts) - 1:
                        lines.append(f"{indent}{iop} {iterm})")
                    else:
                        lines.append(f"{indent}{iop} {iterm}")
                idx += 1
                continue

        # Wrap very long IN (...) lists onto indented lines so they don't overflow horizontally
        in_match = re.search(r"\bIN\s*\(([^()]{72,})\)", term, re.IGNORECASE)
        if in_match and len(prefix) + len(term) > 92:
            before = term[: in_match.start(1)]
            after = term[in_match.end(1) :]
            items = _split_top_level_commas(in_match.group(1))
            if len(items) >= 2:
                indent = " " * (len(prefix) + 4)
                wrapped_lines: list[str] = []
                cur = f"{prefix}{before}"
                for j, item in enumerate(items):
                    sep = ", " if j < len(items) - 1 else ""
                    piece = f"{item}{sep}"
                    if j == 0 or len(cur) + len(piece) <= 86:
                        cur += piece
                    else:
                        wrapped_lines.append(cur.rstrip())
                        cur = f"{indent}{piece}"
                wrapped_lines.append(f"{cur}{after}")
                lines.extend(wrapped_lines)
                idx += 1
                continue

        lines.append(f"{prefix}{term}")
        idx += 1
    return lines


def format_sql(sql: str) -> str:
    """Pretty-print a ClickHouse SQL query into readable multi-line form.

    Preserves string literals, regexes, and nested subqueries untouched while
    breaking top-level clauses, SELECT lists, and WHERE conjuncts cleanly.
    """
    stripped = sql.strip()
    if not stripped or stripped.upper().startswith("MCP:"):
        return stripped
    # Already nicely formatted multi-line SQL with 4+ lines: keep tidy as-is
    if stripped.count("\n") >= 4 and max(len(line) for line in stripped.splitlines()) <= 105:
        return stripped

    flat = _normalize_sql_whitespace(stripped)
    if len(flat) <= 78:
        return flat

    # Locate top-level clause boundaries (paren depth == 0, outside literals/comments)
    boundaries: list[tuple[int, int, str]] = []
    depth = 0
    for start, end, kind in _tokenize_sql_top_level(flat):
        if kind != "code":
            continue
        chunk = flat[start:end]
        pos = 0
        while pos < len(chunk):
            ch = chunk[pos]
            if ch == "(":
                depth += 1
                pos += 1
                continue
            if ch == ")":
                depth = max(0, depth - 1)
                pos += 1
                continue
            if depth == 0 and ch.isalpha():
                abs_pos = start + pos
                prev_ok = abs_pos == 0 or not (flat[abs_pos - 1].isalnum() or flat[abs_pos - 1] == "_")
                if prev_ok:
                    m = _CLAUSE_PATTERN.match(chunk, pos)
                    if m:
                        kw = re.sub(r"\s+", " ", m.group(1).upper())
                        # Avoid splitting `SHOW CREATE TABLE` or `EXTRACT(... FROM ...)` (latter is depth>0)
                        boundaries.append((abs_pos, abs_pos + len(m.group(1)), kw))
                        pos += len(m.group(1))
                        continue
            pos += 1

    if not boundaries:
        return flat

    out_lines: list[str] = []
    if boundaries[0][0] > 0:
        preamble = flat[: boundaries[0][0]].strip()
        if preamble:
            out_lines.append(preamble)

    for idx, (_c_start, c_end, kw) in enumerate(boundaries):
        next_start = boundaries[idx + 1][0] if idx + 1 < len(boundaries) else len(flat)
        body = flat[c_end:next_start].strip()
        if kw == "SELECT":
            items = _split_top_level_commas(body)
            out_lines.extend(_wrap_select_items(items))
        elif kw in {"WHERE", "PREWHERE", "HAVING"}:
            out_lines.extend(_format_where_body(kw, body))
        elif kw == "WITH" and len(body) > 76:
            cte_items = _split_top_level_commas(body)
            if len(cte_items) > 1:
                out_lines.append("WITH")
                for j, item in enumerate(cte_items):
                    comma = "," if j < len(cte_items) - 1 else ""
                    out_lines.append(f"  {item}{comma}")
            else:
                out_lines.append(f"WITH {body}")
        else:
            out_lines.append(f"{kw} {body}" if body else kw)

    return "\n".join(out_lines)


def _extract_named_entities(sql: str) -> list[str]:
    """Extract referenced microservice/container names (``ts-*`` or ``%mongo%``) from SQL."""
    found: list[str] = []
    if re.search(r"container_name\s+i?like\s+'%mongo%'", sql, re.IGNORECASE):
        found.append("mongo")
    for m in re.finditer(r"'(ts-[a-z0-9-]+)'", sql, re.IGNORECASE):
        svc = m.group(1)
        if svc not in found:
            found.append(svc)
    return found


def _format_entity_list(entities: list[str], *, limit: int = 2) -> str:
    """Format a short list of service/container names cleanly."""
    if not entities:
        return ""
    if len(entities) <= limit:
        return ", ".join(entities)
    return f"{', '.join(entities[:limit])} (+{len(entities) - limit} more)"


def _extract_search_summary(sql: str) -> str:
    """Summarize text search terms in a ClickHouse log predicate cleanly."""
    # Check explicit hasAnyTokens / hasToken
    tok_match = re.search(r"has(?:Any|All)?Tokens?(?:CaseInsensitive)?\s*\([^,]+,\s*(\[[^\]]+\]|'[^']+')", sql, re.I)
    if tok_match:
        raw_toks = re.findall(r"'([^']+)'", tok_match.group(1))
        if raw_toks:
            shown = "/".join(raw_toks[:3])
            return shown + ("/..." if len(raw_toks) > 3 else "")

    # Check regex match on message
    low = sql.lower()
    terms: list[str] = []
    if re.search(r"error|warn", low):
        terms.append("ERROR/WARN")
    if "exception" in low or "caused by" in low:
        terms.append("exception")
    if "socket" in low or "connection" in low or "timeout" in low:
        terms.append("socket/timeout")
    if "token" in low or "jwt" in low or "login" in low:
        terms.append("auth/token")
    if "javaagent" in low or "jar" in low or "oom" in low:
        terms.append("startup/crash")
    if "500" in low or "503" in low:
        terms.append("HTTP 5xx")
    if terms:
        return " & ".join(terms[:2])

    # Fallback: first ILIKE / LIKE pattern on message
    ilike = re.search(r"message\s+i?like\s+'%?([^'%]{2,28})%?'", sql, re.I)
    if ilike:
        return f"'{ilike.group(1)}'"
    return ""


def _clean_group_cols(sql: str) -> str:
    """Extract clean human-readable GROUP BY dimensions."""
    m = re.search(r"\bGROUP\s+BY\s+(.+?)(?:\bHAVING\b|\bORDER\b|\bLIMIT\b|\bSETTINGS\b|$)", sql, re.I | re.S)
    if not m:
        return ""
    raw = m.group(1).strip()
    cols = _split_top_level_commas(raw)
    labels: list[str] = []
    for col in cols[:3]:
        c = col.lower()
        if "tostartofminute" in c or c in {"m", "min", "minute"}:
            lbl = "minute"
        elif "tostartofinterval" in c or "tostartof" in c:
            lbl = "time bucket"
        elif "container_name" in c:
            lbl = "container"
        elif "service_name" in c:
            lbl = "service"
        elif "method_name" in c:
            lbl = "method"
        elif "template" in c:
            lbl = "template"
        elif "status_code" in c:
            lbl = "status"
        elif c in {"1", "2", "3"}:
            continue
        else:
            lbl = col.split()[-1].strip("`")
        if lbl not in labels:
            labels.append(lbl)
    return ", ".join(labels)


def describe_query(query: QueryRecord) -> str:
    """Produce a concise, plain-English 1-line caption for a query or MCP call."""
    sql = query.sql.strip()
    upper = sql.upper()
    flags = set(query.flags or [])

    if upper.startswith("MCP:"):
        call = sql[4:].strip()
        # Clean noisy default flag on list_tables
        call = re.sub(r",\s*include_detailed_columns=(?:False|True)", "", call)
        return call

    if "PRIMITIVE:diff_latency_ratio" in flags:
        return "Run diff_latency_ratio MCP tool on 1m trace rollups"
    if "PRIMITIVE:diff_log_templates" in flags:
        return "Run diff_log_templates MCP tool on 1m log templates"

    if query.query_intent == "schema_probe" or upper.startswith(("SHOW ", "DESCRIBE ", "DESC ", "EXPLAIN ")):
        if "SYSTEM." in upper:
            return "Inspect ClickHouse system metadata"
        return "Inspect table schema / sample rows"

    table = query.target_table or ""
    entities = _extract_named_entities(sql)
    ent_str = _format_entity_list(entities)
    group_str = _clean_group_cols(sql)
    has_pre_post = bool(re.search(r"\b(?:countIf|sumIf|quantileIf|avgIf|maxIf)\s*\(", sql, re.I)) and bool(
        re.search(r"(?:timestamp|minute)\s*<", sql, re.I)
    )
    has_order_desc = bool(re.search(r"\bORDER\s+BY\b.*?\b(?:p95_ms|p99_ms|max_ms|duration_ms|ms)\s+DESC\b", sql, re.I))
    has_order_ts = bool(re.search(r"\bORDER\s+BY\s+(?:timestamp|minute)\b", sql, re.I))
    search_terms = _extract_search_summary(sql)

    # Trace ID drill-down (check explicit WHERE filter, not just SELECT trace_id)
    if re.search(r"\btrace_id\s*(?:=|IN\b)", sql, re.I):
        ids = re.findall(r"'([0-9a-f]{16,32})'", sql, re.I)
        if len(ids) > 1:
            return f"Fetch spans for {len(ids)} traces"
        if len(ids) == 1:
            return f"Fetch spans for trace {ids[0][:8]}…"
        return "Fetch trace spans by trace_id"

    if table == "traces_1m":
        if has_pre_post:
            base = "Compare pre- vs. post-incident 1m trace latency"
            return f"{base} for {ent_str}" if ent_str else (f"{base} by {group_str}" if group_str else base)
        if has_order_desc:
            base = "List slowest 1m trace rollups"
            return f"{base} for {ent_str}" if ent_str else f"{base} by p95"
        if group_str:
            base = f"Aggregate 1m trace rollups by {group_str}"
            return f"{base} ({ent_str})" if ent_str else base
        return f"Inspect 1m trace rollups for {ent_str}" if ent_str else "Inspect 1m trace rollups"

    if table == "logs_1m_templates":
        if has_pre_post:
            base = "Compare pre- vs. post-incident log templates"
            return f"{base} for {ent_str}" if ent_str else base
        if ent_str:
            return f"Inspect 1m log templates for {ent_str}"
        return "Inspect 1m log template counts"

    if table == "logs":
        if "toStartOfMinute" in sql and group_str:
            base = "Check per-minute log volume"
            if search_terms:
                base = f"Check per-minute {search_terms} log counts"
            return f"{base} for {ent_str}" if ent_str else base
        if has_pre_post:
            if search_terms:
                base = f"Compare pre- vs. post-incident {search_terms} logs"
            else:
                base = "Compare pre- vs. post-incident log counts"
            return f"{base} ({ent_str})" if ent_str else (f"{base} by {group_str}" if group_str else base)
        if group_str:
            base = f"Count {search_terms} logs by {group_str}" if search_terms else f"Aggregate logs by {group_str}"
            return f"{base} ({ent_str})" if ent_str else base
        if has_order_ts:
            if search_terms and ent_str:
                return f"Pull chronological {search_terms} logs for {ent_str}"
            if ent_str:
                return f"Pull chronological logs for {ent_str}"
            if search_terms:
                return f"Pull chronological {search_terms} logs"
            return "Pull chronological log window"
        if search_terms:
            return f"Search logs for {search_terms}" + (f" in {ent_str}" if ent_str else "")
        return f"Sample logs for {ent_str}" if ent_str else "Sample raw logs"

    if table == "traces":
        if has_pre_post:
            base = "Compare pre- vs. post-incident trace latency"
            return f"{base} for {ent_str}" if ent_str else (f"{base} by {group_str}" if group_str else base)
        if has_order_desc and not group_str:
            return f"Find slowest spans across {ent_str}" if ent_str else "Find slowest trace spans"
        if group_str:
            base = f"Aggregate trace latency by {group_str}"
            return f"{base} ({ent_str})" if ent_str else base
        if has_order_ts:
            return f"Pull chronological spans for {ent_str}" if ent_str else "Pull chronological trace spans"
        return f"Query trace spans for {ent_str}" if ent_str else "Query trace spans"

    return "Run ClickHouse SQL query"


def load_run_traces(results_dir: Path) -> list[RunTrace]:
    """Load all ``run_*.json`` files from ``results_dir`` sorted by ``run_id``."""
    traces: list[RunTrace] = []
    for path in sorted(results_dir.rglob("run_*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        traces.append(RunTrace.from_dict(payload))
    return traces


def export_traces_parquet(traces: list[RunTrace], parquet_path: Path) -> Path:
    """Flatten all queries across ``traces`` into a DuckDB-friendly ``traces.parquet``."""
    rows: list[dict[str, Any]] = []
    for trace in traces:
        grade = grade_strict(trace)
        for turn in trace.turns:
            for query in turn.queries:
                explain = query.telemetry.explain
                rows.append(
                    {
                        "run_id": trace.run_id,
                        "experiment_name": trace.experiment_name,
                        "incident_id": trace.incident_id,
                        "engine": trace.engine,
                        "schema_variant": trace.schema_variant,
                        "prompt_variant": trace.prompt_variant,
                        "model": trace.model,
                        "seed": trace.seed,
                        "ground_truth_service": trace.ground_truth_service,
                        "ground_truth_fault": trace.ground_truth_fault,
                        "mentioned_ground_truth_service": trace.mentioned_ground_truth_service,
                        "strict_passed": grade.passed,
                        "strict_service_ok": grade.service_ok,
                        "turn_idx": turn.turn_idx,
                        "is_parallel_turn": turn.is_parallel,
                        "llm_wall_ms": turn.llm_wall_ms,
                        "input_tokens": turn.input_tokens,
                        "cached_input_tokens": turn.cached_input_tokens,
                        "output_tokens": turn.output_tokens,
                        "query_id": query.query_id,
                        "call_idx_in_turn": query.call_idx_in_turn,
                        "batch_size": query.batch_size,
                        "sql": query.sql,
                        "db_wall_ms": query.db_wall_ms,
                        "query_duration_ms": query.telemetry.query_duration_ms,
                        "read_rows": query.telemetry.read_rows,
                        "read_bytes": query.telemetry.read_bytes,
                        "memory_usage_bytes": query.telemetry.memory_usage_bytes,
                        "rows_returned": query.rows_returned,
                        "rows_shown": query.rows_shown,
                        "truncated": query.truncated,
                        "error": query.error,
                        "target_table": query.target_table,
                        "query_intent": query.query_intent,
                        "text_predicate_style": query.text_predicate_style,
                        "primary_key_used": explain.primary_key_used if explain else False,
                        "secondary_indexes_used": ",".join(explain.secondary_indexes_used) if explain else "",
                        "selected_granules": explain.selected_granules if explain else None,
                        "total_granules": explain.total_granules if explain else None,
                        "granule_selectivity": query.granule_selectivity,
                        "scan_fraction": query.scan_fraction,
                        "projected_50tb_cold_scan_gb": query.projected_50tb_cold_scan_gb,
                        "unique_template_ratio": query.unique_template_ratio,
                        "window_overlap_prev": query.window_overlap_prev,
                        "flags": ",".join(query.flags),
                    }
                )

    parquet_path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        empty = pa.table({"run_id": pa.array([], type=pa.string())})
        pq.write_table(empty, parquet_path)
        return parquet_path

    table = pa.Table.from_pylist(rows)
    pq.write_table(table, parquet_path, compression="zstd")
    return parquet_path


def _enrich_run_payload(
    trace: RunTrace,
    *,
    setup_meta: SetupDisplayMeta,
    grade: GradeResult,
    cost_usd: float,
) -> dict[str, Any]:
    """Serialize ``trace`` with viewer display fields (grade, cost, captions, formatted SQL)."""
    payload = trace.to_dict()
    payload["setup_key"] = setup_meta.key
    payload["setup_title"] = setup_meta.title
    payload["cost_usd"] = cost_usd
    payload["grade"] = {
        "passed": grade.passed,
        "service_ok": grade.service_ok,
        "mechanism_ok": grade.mechanism_ok,
        "primary_service_named": grade.primary_service_named,
        "reason": grade.reason,
    }
    for turn, turn_dict in zip(trace.turns, payload["turns"], strict=True):
        for query, q_dict in zip(turn.queries, turn_dict["queries"], strict=True):
            q_dict["caption"] = describe_query(query)
            q_dict["formatted_sql"] = format_sql(query.sql)
    return payload


def _build_manifest_and_enriched_runs(
    traces_by_experiment: list[tuple[str, list[RunTrace]]],
    *,
    featured_run_id: str | None = None,
) -> tuple[dict[str, Any], dict[str, tuple[str, dict[str, Any]]]]:
    """Build viewer manifest + enriched per-run JSON payloads keyed by ``run_id``."""
    experiments_summary: list[dict[str, Any]] = []
    run_entries: list[dict[str, Any]] = []
    enriched_runs: dict[str, tuple[str, dict[str, Any]]] = {}

    incident_info: dict[str, dict[str, Any]] = {}
    incident_setup_counts: dict[str, dict[str, list[bool]]] = defaultdict(lambda: defaultdict(list))

    setup_order_map: dict[str, int] = {}

    for idx, (exp_name, traces) in enumerate(traces_by_experiment):
        if not traces:
            continue
        meta = _setup_meta_for(exp_name, fallback_order=idx)
        setup_order_map[meta.key] = meta.order

        grades = [grade_strict(t) for t in traces]
        pass_metrics = summarize_pass_metrics(grades, ks=(1, 3))
        macro_raw = pass_metrics["macro"]
        macro: dict[str, float] = macro_raw if isinstance(macro_raw, dict) else {}

        costs = [estimate_run_cost_usd(t) for t in traces]
        n = len(traces)
        sql_counts: list[int] = []
        rows_scanned_list: list[int] = []
        bytes_read_list: list[int] = []
        wall_ms_list: list[float] = []

        for trace, grade, cost_usd in zip(traces, grades, costs, strict=True):
            sql_qs = [q for q in trace.all_queries() if not q.sql.strip().upper().startswith("MCP:")]
            run_rows = sum(q.telemetry.read_rows for q in sql_qs)
            run_bytes = sum(q.telemetry.read_bytes for q in sql_qs)
            sql_counts.append(len(sql_qs))
            rows_scanned_list.append(run_rows)
            bytes_read_list.append(run_bytes)
            wall_ms_list.append(trace.total_wall_ms)

            data_path = f"data/runs/{meta.key}/{trace.run_id}.json"
            enriched = _enrich_run_payload(trace, setup_meta=meta, grade=grade, cost_usd=cost_usd)
            enriched_runs[trace.run_id] = (data_path, enriched)

            run_entries.append(
                {
                    "run_id": trace.run_id,
                    "experiment_name": trace.experiment_name,
                    "setup_key": meta.key,
                    "setup_order": meta.order,
                    "incident_id": trace.incident_id,
                    "ground_truth_service": trace.ground_truth_service,
                    "ground_truth_fault": trace.ground_truth_fault,
                    "alert_time_utc": trace.alert_time_utc,
                    "model": trace.model,
                    "seed": trace.seed,
                    "passed": grade.passed,
                    "service_ok": grade.service_ok,
                    "grade_reason": grade.reason,
                    "turns": len(trace.turns),
                    "sql_queries": len(sql_qs),
                    "read_rows": run_rows,
                    "read_bytes": run_bytes,
                    "total_wall_ms": round(trace.total_wall_ms, 1),
                    "total_llm_ms": round(trace.total_llm_ms, 1),
                    "total_db_ms": round(trace.total_db_ms, 1),
                    "cost_usd": cost_usd,
                    "data_path": data_path,
                }
            )

            incident_info.setdefault(
                trace.incident_id,
                {
                    "incident_id": trace.incident_id,
                    "ground_truth_service": trace.ground_truth_service,
                    "ground_truth_fault": trace.ground_truth_fault,
                    "alert_time_utc": trace.alert_time_utc,
                },
            )
            incident_setup_counts[trace.incident_id][meta.key].append(grade.passed)

        experiments_summary.append(
            {
                "experiment_name": exp_name,
                "key": meta.key,
                "title": meta.title,
                "order": meta.order,
                "n_runs": n,
                "pass_at_1": macro.get("pass@1"),
                "pass_at_3": macro.get("pass@3"),
                "pass_hat_3": macro.get("pass^3"),
                "right_service_rate": round(sum(1 for g in grades if g.service_ok) / n, 4),
                "avg_cost_usd": round(sum(costs) / n, 4),
                "avg_turns": round(sum(len(t.turns) for t in traces) / n, 2),
                "wall_p50_ms": round(statistics.median(wall_ms_list), 1),
                "avg_sql_queries": round(sum(sql_counts) / n, 2),
                "avg_rows_scanned": round(sum(rows_scanned_list) / n, 1),
                "avg_read_bytes": round(sum(bytes_read_list) / n, 1),
                "avg_db_ms": round(sum(t.total_db_ms for t in traces) / n, 1),
            }
        )

    experiments_summary.sort(key=lambda item: int(item["order"]))

    incidents_list: list[dict[str, Any]] = []
    for inc_id in sorted(incident_info.keys()):
        info = dict(incident_info[inc_id])
        by_setup: list[dict[str, Any]] = []
        for s_key in sorted(incident_setup_counts[inc_id].keys(), key=lambda k: setup_order_map.get(k, 99)):
            outcomes = incident_setup_counts[inc_id][s_key]
            by_setup.append({"setup_key": s_key, "passes": sum(1 for ok in outcomes if ok), "total": len(outcomes)})
        info["by_setup"] = by_setup
        incidents_list.append(info)

    resolved_featured = featured_run_id if (featured_run_id and featured_run_id in enriched_runs) else None
    manifest: dict[str, Any] = {
        "featured_run_id": resolved_featured,
        "experiments": experiments_summary,
        "incidents": incidents_list,
        "runs": run_entries,
    }
    return manifest, enriched_runs


def build_html_report(traces: list[RunTrace], output_html: Path) -> Path:
    """Build a self-contained single-file interactive HTML trace viewer."""
    grouped: dict[str, list[RunTrace]] = defaultdict(list)
    for trace in traces:
        grouped[trace.experiment_name].append(trace)

    ordered = sorted(grouped.items(), key=lambda pair: (_setup_meta_for(pair[0]).order, pair[0]))
    manifest, enriched_runs = _build_manifest_and_enriched_runs(ordered, featured_run_id=DEFAULT_FEATURED_RUN_ID)
    bundle = {
        "manifest": manifest,
        "runs_by_id": {run_id: payload for run_id, (_, payload) in enriched_runs.items()},
    }
    # Escape closing script tags so arbitrary log messages cannot break the inline script block
    embedded_json = json.dumps(bundle).replace("</", "<\\/")
    html = VIEWER_HTML_TEMPLATE.replace("__EMBEDDED_BUNDLE_JSON__", embedded_json)
    output_html.parent.mkdir(parents=True, exist_ok=True)
    output_html.write_text(html, encoding="utf-8")
    return output_html


def build_static_site(
    experiment_dirs: list[Path],
    output_dir: Path,
    *,
    featured_run_id: str | None = DEFAULT_FEATURED_RUN_ID,
) -> dict[str, Any]:
    """Generate a fast, lazy-loaded GitHub Pages static trace viewer site under ``output_dir``.

    Writes:
    - ``<output_dir>/index.html`` (lightweight viewer shell fetching ``data/manifest.json``)
    - ``<output_dir>/.nojekyll``
    - ``<output_dir>/data/manifest.json`` (scorecard + incident matrix + run index)
    - ``<output_dir>/data/runs/<setup_key>/<run_id>.json`` (enriched lossless run traces)
    - ``<output_dir>/data/parquet/<setup_key>.parquet`` (DuckDB-queryable flattened tables)
    """
    traces_by_exp: list[tuple[str, list[RunTrace]]] = []
    for exp_dir in experiment_dirs:
        traces = load_run_traces(exp_dir)
        if not traces:
            continue
        exp_name = traces[0].experiment_name or exp_dir.name
        traces_by_exp.append((exp_name, traces))

    if not traces_by_exp:
        raise ValueError("No run_*.json traces found in the provided experiment directories.")

    traces_by_exp.sort(key=lambda pair: (_setup_meta_for(pair[0]).order, pair[0]))
    manifest, enriched_runs = _build_manifest_and_enriched_runs(traces_by_exp, featured_run_id=featured_run_id)

    data_dir = output_dir / "data"
    if data_dir.exists():
        shutil.rmtree(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)

    # Write per-run JSON files (compact JSON without pretty indentation to keep repo & transfer small)
    for _, (rel_path, payload) in enriched_runs.items():
        target = output_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")

    # Export one compact DuckDB-friendly Parquet file per experiment setup
    parquet_dir = data_dir / "parquet"
    parquet_dir.mkdir(parents=True, exist_ok=True)
    for idx, (exp_name, traces) in enumerate(traces_by_exp):
        meta = _setup_meta_for(exp_name, fallback_order=idx)
        export_traces_parquet(traces, parquet_dir / f"{meta.key}.parquet")

    # Write manifest + lightweight HTML shell + .nojekyll
    (data_dir / "manifest.json").write_text(json.dumps(manifest, separators=(",", ":")), encoding="utf-8")
    html = VIEWER_HTML_TEMPLATE.replace("__EMBEDDED_BUNDLE_JSON__", "null")
    (output_dir / "index.html").write_text(html, encoding="utf-8")
    (output_dir / ".nojekyll").write_text("", encoding="utf-8")

    return {
        "output_dir": str(output_dir),
        "experiments": len(manifest["experiments"]),
        "incidents": len(manifest["incidents"]),
        "runs": len(manifest["runs"]),
        "featured_run_id": manifest["featured_run_id"],
    }
