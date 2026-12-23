"""Generic, baseline-aware observability MCP primitives backed by ClickHouse SQL.

Used for Arm 2 of the controlled ablation (DB Schema vs. DB Interface vs. Agent
Intelligence). Both primitives are strictly domain-generic (zero hardcoded
service names, endpoints, or fault strings) and execute their SQL through the
official ``mcp-clickhouse`` ``run_query`` tool under the exact same
per-run read-only user and ``max_memory_usage`` governor so all DB work is
accounted for identically in ``system.query_log``.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any

UTC_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}$")
IDENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")

OBSERVABILITY_PRIMITIVE_NAMES: frozenset[str] = frozenset(
    {
        "diff_latency_ratio",
        "diff_log_templates",
    }
)


# Strictly generic structural log normalization expression shared by `logs_1m_templates`
# rollup population and Arm 2's `diff_log_templates` primitive (zero incident-specific patterns).
LOG_TEMPLATE_NORM_EXPR: str = (
    "replaceRegexpAll("
    "replaceRegexpAll("
    "replaceRegexpAll("
    "replaceRegexpAll("
    "replaceRegexpAll("
    "substringIndex(left(message, 180), '\\n', 1), "
    r"'^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:\s*[+-]\d{4}|Z)?\s*', ''), "
    r"'\[[^\]]{1,40}\]', '[<T>]'), "
    r"'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}', '<UUID>'), "
    r"'(?:eyJ[A-Za-z0-9_.-]{16,}|[0-9a-f]{16,})', '<TOK>'), "
    r"'\b\d{4,}\b', '<N>')"
)


def parse_utc_timestamp(value: str) -> datetime:
    """Strictly parse a ``YYYY-MM-DD HH:MM:SS`` UTC timestamp string."""
    cleaned = value.strip().replace("T", " ").rstrip("Z")
    if not UTC_TS_RE.match(cleaned):
        raise ValueError(f"Expected UTC timestamp 'YYYY-MM-DD HH:MM:SS', got {value!r}")
    return datetime.strptime(cleaned, "%Y-%m-%d %H:%M:%S")


def _hour_buckets_between(start: datetime, end: datetime) -> list[str]:
    """Return all ``YYYY-MM-DD HH:00:00`` hour buckets overlapping ``[start, end]``."""
    cur = start.replace(minute=0, second=0, microsecond=0)
    end_hr = end.replace(minute=0, second=0, microsecond=0)
    buckets: list[str] = []
    while cur <= end_hr:
        buckets.append(cur.strftime("%Y-%m-%d %H:%M:%S"))
        cur += timedelta(hours=1)
    return buckets


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    """Coerce an optional tool argument to a bounded integer."""
    if val is None:
        return default
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, parsed))


def get_observability_primitive_schemas() -> list[dict[str, Any]]:
    """Return OpenAI Responses API function schemas for the two Arm 2 primitives."""
    return [
        {
            "type": "function",
            "name": "diff_latency_ratio",
            "description": (
                "Compare pre-incident baseline vs. incident-window latency, error counts, and "
                "traffic volume for every (service_name, method_name) using the 1-minute rollup "
                "table `observability.traces_1m`. Ranks regressions by relative ratio "
                "(p95_post / p95_pre) alongside absolute deltas and sharp traffic drops."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "alert_time_utc": {
                        "type": "string",
                        "description": "Alert timestamp in UTC ('YYYY-MM-DD HH:MM:SS').",
                    },
                    "pre_minutes": {
                        "type": "integer",
                        "description": "Baseline window length in minutes before the gap (default 10).",
                    },
                    "post_minutes": {
                        "type": "integer",
                        "description": "Minutes after alert_time_utc to include in the incident window (default 5).",
                    },
                    "pre_gap_minutes": {
                        "type": "integer",
                        "description": (
                            "Minutes immediately preceding alert_time_utc assigned to the incident window "
                            "to account for alert detection lag (default 2)."
                        ),
                    },
                    "min_samples": {
                        "type": "integer",
                        "description": "Minimum spans in baseline or incident window to report (default 10).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum rows per summary section (default 20).",
                    },
                },
                "required": ["alert_time_utc"],
            },
            "strict": False,
        },
        {
            "type": "function",
            "name": "diff_log_templates",
            "description": (
                "Compare pre-incident vs. incident-window log template rates using the pre-aggregated "
                "1-minute template rollup table `observability.logs_1m_templates`. Reports BOTH newly "
                "appeared/spiked templates and templates that dropped sharply or vanished."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "alert_time_utc": {
                        "type": "string",
                        "description": "Alert timestamp in UTC ('YYYY-MM-DD HH:MM:SS').",
                    },
                    "pre_minutes": {
                        "type": "integer",
                        "description": "Baseline window length in minutes before the gap (default 10).",
                    },
                    "post_minutes": {
                        "type": "integer",
                        "description": "Minutes after alert_time_utc to include in the incident window (default 5).",
                    },
                    "pre_gap_minutes": {
                        "type": "integer",
                        "description": (
                            "Minutes immediately preceding alert_time_utc assigned to the incident window (default 2)."
                        ),
                    },
                    "container_name": {
                        "type": "string",
                        "description": "Optional single container_name to filter to.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum rows per section (spiked and dropped, default 15).",
                    },
                },
                "required": ["alert_time_utc"],
            },
            "strict": False,
        },
    ]


def build_diff_latency_ratio_sql(args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Build deterministic ClickHouse SQL for ``diff_latency_ratio`` on ``observability.traces_1m``."""
    alert_dt = parse_utc_timestamp(str(args["alert_time_utc"]))
    pre_minutes = _clamp_int(args.get("pre_minutes"), 10, 1, 60)
    post_minutes = _clamp_int(args.get("post_minutes"), 5, 1, 30)
    pre_gap = _clamp_int(args.get("pre_gap_minutes"), 2, 0, 15)
    min_samples = _clamp_int(args.get("min_samples"), 10, 1, 1000)
    limit = _clamp_int(args.get("limit"), 20, 5, 50)

    split_dt = alert_dt - timedelta(minutes=pre_gap)
    pre_start = split_dt - timedelta(minutes=pre_minutes)
    post_end = alert_dt + timedelta(minutes=post_minutes)
    post_span_mins = max(1, pre_gap + post_minutes)

    pre_start_s = pre_start.strftime("%Y-%m-%d %H:%M:%S")
    split_s = split_dt.strftime("%Y-%m-%d %H:%M:%S")
    post_end_s = post_end.strftime("%Y-%m-%d %H:%M:%S")

    sql = (
        "SELECT service_name, method_name, "
        f"sumIf(span_count, minute < '{split_s}') AS spans_pre, "
        f"sumIf(span_count, minute >= '{split_s}') AS spans_post, "
        f"sumIf(error_count, minute < '{split_s}') AS errs_pre, "
        f"sumIf(error_count, minute >= '{split_s}') AS errs_post, "
        f"round(sumIf(p50_ms * span_count, minute < '{split_s}') / greatest(spans_pre, 1), 2) AS p50_pre, "
        f"round(sumIf(p50_ms * span_count, minute >= '{split_s}') / greatest(spans_post, 1), 2) AS p50_post, "
        f"round(sumIf(p95_ms * span_count, minute < '{split_s}') / greatest(spans_pre, 1), 2) AS p95_pre, "
        f"round(sumIf(p95_ms * span_count, minute >= '{split_s}') / greatest(spans_post, 1), 2) AS p95_post, "
        f"round(maxIf(p95_ms, minute >= '{split_s}'), 2) AS peak_p95_post, "
        f"round(maxIf(max_ms, minute >= '{split_s}'), 2) AS max_post, "
        "round(p95_post / greatest(p95_pre, 0.5), 2) AS p95_ratio, "
        "round(p95_post - p95_pre, 2) AS p95_delta_ms, "
        f"round((spans_post / {post_span_mins}.0) / greatest(spans_pre / {pre_minutes}.0, 0.1), 2) AS vol_ratio "
        "FROM observability.traces_1m "
        f"WHERE minute >= '{pre_start_s}' AND minute < '{post_end_s}' "
        "GROUP BY service_name, method_name "
        f"HAVING spans_pre >= {min_samples} OR spans_post >= {min_samples} "
        "ORDER BY p95_ratio DESC "
        "LIMIT 250"
    )
    meta = {
        "pre_window": f"[{pre_start_s}, {split_s})",
        "post_window": f"[{split_s}, {post_end_s})",
        "min_samples": min_samples,
        "limit": limit,
    }
    return sql, meta


def format_diff_latency_ratio_output(raw_mcp_output: str, meta: dict[str, Any]) -> str:
    """Format raw JSON rows from ``run_query`` into a compact latency + volume diff report."""
    try:
        payload = json.loads(raw_mcp_output)
    except json.JSONDecodeError:
        return raw_mcp_output
    if not isinstance(payload, dict) or not isinstance(payload.get("columns"), list):
        return raw_mcp_output

    cols = [str(c) for c in payload["columns"]]
    rows = [dict(zip(cols, r, strict=False)) for r in payload.get("rows", []) if isinstance(r, list)]
    limit = int(meta.get("limit", 20))
    min_samples = int(meta.get("min_samples", 10))
    trunc_note = " [MCP result truncated at 32 KiB]" if payload.get("truncated") else ""

    lines = [
        f"Baseline window: {meta['pre_window']} | Incident window: {meta['post_window']}{trunc_note}",
        f"Total (service, method) pairs evaluated: {len(rows)}",
        "",
        "### Top Latency Regressions (ranked by relative p95_ratio = p95_post / p95_pre)",
        "service_name | method_name | spans_pre | spans_post | p50_pre->post | p95_pre->post (peak) | p95_ratio | p95_delta_ms | vol_ratio",
        "-" * 124,
    ]
    comparable = [r for r in rows if int(r.get("spans_pre") or 0) >= min_samples and int(r.get("spans_post") or 0) >= 5]
    comparable.sort(
        key=lambda r: (float(r.get("p95_ratio") or 0.0), float(r.get("p95_delta_ms") or 0.0)),
        reverse=True,
    )
    for r in comparable[:limit]:
        delta_ms = float(r.get("p95_delta_ms") or 0.0)
        lines.append(
            f"{r['service_name']} | {r['method_name']} | {r['spans_pre']} | {r['spans_post']} | "
            f"{r['p50_pre']}->{r['p50_post']}ms | {r['p95_pre']}->{r['p95_post']}ms ({r['peak_p95_post']}ms) | "
            f"{r['p95_ratio']}x | {delta_ms:+.2f}ms | {r['vol_ratio']}x"
        )

    drops = [
        r
        for r in rows
        if (int(r.get("spans_pre", 0)) >= min_samples and float(r.get("vol_ratio", 1.0)) <= 0.65)
        or int(r.get("errs_post", 0)) > int(r.get("errs_pre", 0))
    ]
    drops.sort(
        key=lambda r: (int(r.get("errs_post", 0)) - int(r.get("errs_pre", 0)), -float(r.get("vol_ratio", 1.0))),
        reverse=True,
    )
    if drops:
        lines.extend(
            [
                "",
                "### Traffic Drops or Error Spikes (vol_ratio <= 0.65 or errs_post > errs_pre)",
                "service_name | method_name | spans_pre | spans_post | vol_ratio | errs_pre->post | p95_pre->post",
                "-" * 100,
            ]
        )
        for r in drops[: min(12, limit)]:
            lines.append(
                f"{r['service_name']} | {r['method_name']} | {r['spans_pre']} | {r['spans_post']} | "
                f"{r['vol_ratio']}x | {r['errs_pre']}->{r['errs_post']} | {r['p95_pre']}->{r['p95_post']}ms"
            )
    return "\n".join(lines)


def build_diff_log_templates_sql(args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Build low-memory pre/post log-template diff SQL on ``observability.logs_1m_templates``."""
    alert_dt = parse_utc_timestamp(str(args["alert_time_utc"]))
    pre_minutes = _clamp_int(args.get("pre_minutes"), 10, 1, 60)
    post_minutes = _clamp_int(args.get("post_minutes"), 5, 1, 30)
    pre_gap = _clamp_int(args.get("pre_gap_minutes"), 2, 0, 15)
    limit = _clamp_int(args.get("limit"), 15, 5, 40)

    container_filter = ""
    raw_container = args.get("container_name")
    if isinstance(raw_container, str) and raw_container.strip():
        cname = raw_container.strip()
        if not IDENT_RE.match(cname):
            raise ValueError(f"Invalid container_name {cname!r}")
        container_filter = f" AND container_name = '{cname}'"

    split_dt = alert_dt - timedelta(minutes=pre_gap)
    pre_start = split_dt - timedelta(minutes=pre_minutes)
    post_end = alert_dt + timedelta(minutes=post_minutes)
    post_span_mins = max(1, pre_gap + post_minutes)

    pre_start_s = pre_start.strftime("%Y-%m-%d %H:%M:%S")
    split_s = split_dt.strftime("%Y-%m-%d %H:%M:%S")
    post_end_s = post_end.strftime("%Y-%m-%d %H:%M:%S")

    sql = (
        "SELECT container_name, template, "
        f"sumIf(line_count, minute < '{split_s}') AS pre_cnt, "
        f"sumIf(line_count, minute >= '{split_s}') AS post_cnt, "
        f"round(pre_cnt / {pre_minutes}.0, 2) AS pre_rpm, "
        f"round(post_cnt / {post_span_mins}.0, 2) AS post_rpm "
        "FROM observability.logs_1m_templates "
        f"WHERE minute >= '{pre_start_s}' AND minute < '{post_end_s}'{container_filter} "
        "GROUP BY container_name, template "
        "HAVING pre_cnt + post_cnt >= 3 "
        "ORDER BY abs(post_rpm - pre_rpm) DESC "
        "LIMIT 120"
    )
    meta = {
        "pre_window": f"[{pre_start_s}, {split_s})",
        "post_window": f"[{split_s}, {post_end_s})",
        "pre_minutes": pre_minutes,
        "post_span_mins": post_span_mins,
        "limit": limit,
    }
    return sql, meta


def format_diff_log_templates_output(raw_mcp_output: str, meta: dict[str, Any]) -> str:
    """Format raw template-diff JSON rows into Spiked/New and Dropped/Vanished sections."""
    try:
        payload = json.loads(raw_mcp_output)
    except json.JSONDecodeError:
        return raw_mcp_output
    if not isinstance(payload, dict) or not isinstance(payload.get("columns"), list):
        return raw_mcp_output

    cols = [str(c) for c in payload["columns"]]
    rows = [dict(zip(cols, r, strict=False)) for r in payload.get("rows", []) if isinstance(r, list)]
    limit = int(meta.get("limit", 15))
    trunc_note = " [MCP result truncated at 32 KiB]" if payload.get("truncated") else ""

    spiked: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for r in rows:
        pre_rpm = float(r.get("pre_rpm") or 0.0)
        post_rpm = float(r.get("post_rpm") or 0.0)
        pre_cnt = int(r.get("pre_cnt") or 0)
        post_cnt = int(r.get("post_cnt") or 0)
        if (pre_cnt == 0 and post_cnt >= 3) or (post_cnt >= 3 and post_rpm >= max(pre_rpm * 2.0, pre_rpm + 0.5)):
            spiked.append(r)
        elif pre_cnt >= 5 and post_rpm <= pre_rpm * 0.5:
            dropped.append(r)

    spiked.sort(
        key=lambda r: (
            1 if int(r.get("pre_cnt") or 0) == 0 else 0,
            float(r.get("post_rpm") or 0.0) - float(r.get("pre_rpm") or 0.0),
        ),
        reverse=True,
    )
    dropped.sort(
        key=lambda r: (
            1 if int(r.get("post_cnt") or 0) == 0 else 0,
            float(r.get("pre_rpm") or 0.0) - float(r.get("post_rpm") or 0.0),
        ),
        reverse=True,
    )

    lines = [
        f"Baseline window: {meta['pre_window']} | Incident window: {meta['post_window']}{trunc_note}",
        f"Templates evaluated: {len(rows)} | Spiked/New: {len(spiked)} | Dropped/Vanished: {len(dropped)}",
        "",
        "### Newly Appeared or Spiked Log Templates (post_rpm >= 2x pre_rpm)",
        "container_name | pre_cnt (rpm) -> post_cnt (rpm) | template",
        "-" * 110,
    ]
    if spiked:
        for r in spiked[:limit]:
            tag = "NEW " if int(r["pre_cnt"]) == 0 else ""
            lines.append(
                f"{r['container_name']} | {tag}{r['pre_cnt']} ({r['pre_rpm']}/m) -> "
                f"{r['post_cnt']} ({r['post_rpm']}/m) | {str(r['template'])[:160]}"
            )
    else:
        lines.append("(none)")

    lines.extend(
        [
            "",
            "### Dropped or Vanished Log Templates (post_rpm <= 0.5x pre_rpm)",
            "container_name | pre_cnt (rpm) -> post_cnt (rpm) | template",
            "-" * 110,
        ]
    )
    if dropped:
        for r in dropped[:limit]:
            tag = "GONE " if int(r["post_cnt"]) == 0 else ""
            lines.append(
                f"{r['container_name']} | {tag}{r['pre_cnt']} ({r['pre_rpm']}/m) -> "
                f"{r['post_cnt']} ({r['post_rpm']}/m) | {str(r['template'])[:160]}"
            )
    else:
        lines.append("(none)")

    return "\n".join(lines)
