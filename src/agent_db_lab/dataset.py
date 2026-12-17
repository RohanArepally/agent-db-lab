"""Download, audit, and stitch RCAEval Train Ticket telemetry without data leakage.

Design invariants enforced by this module:
1. Streaming Parquet writes (via ``pyarrow.parquet.ParquetWriter``) keep memory
   usage bounded even across tens of millions of log and trace rows.
2. Each incident is shifted onto a clean synthetic timeline starting at
   ``2026-01-01 00:00:00 UTC`` with a configurable empty gap (default 2 hours)
   between consecutive cases so prior outages never contaminate the next case's
   healthy baseline.
3. No case folder name, suite tag, or ground-truth fault label ever enters the
   stitched Parquet files; ``incidents.json`` is written separately outside the
   stitched data directory.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from agent_db_lab.models import Incident

RCAEVAL_REPO_ID = "phamquiluan/RCAEval"
DEFAULT_BASE_EPOCH = int(datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC).timestamp())
DEFAULT_GAP_SECONDS = 2 * 3600
ALERT_LAG_SECONDS = 120

ERROR_LOG_PATTERN = re.compile(
    r"\b(error|err|exception|fail|failed|timeout|timed out|refused|5\d\d|fatal|panic|oom)\b",
    re.IGNORECASE,
)

LOGS_SCHEMA = pa.schema(
    [
        ("timestamp", pa.timestamp("s", tz="UTC")),
        ("container_name", pa.string()),
        ("message", pa.string()),
    ]
)

TRACES_SCHEMA = pa.schema(
    [
        ("timestamp", pa.timestamp("s", tz="UTC")),
        ("trace_id", pa.string()),
        ("span_id", pa.string()),
        ("parent_span_id", pa.string()),
        ("service_name", pa.string()),
        ("duration_ms", pa.float64()),
        ("status_code", pa.string()),
        ("method_name", pa.string()),
    ]
)


@dataclass(frozen=True)
class CaseAuditResult:
    """Phase 0 solvability summary for one raw RCAEval case."""

    source_case: str
    suite: str
    service: str
    fault: str
    log_rows: int
    trace_rows: int
    pre_error_rate: float
    post_error_rate: float
    pre_trace_error_rate: float
    post_trace_error_rate: float
    pre_p95_duration_ms: float
    post_p95_duration_ms: float
    observable_in_logs_traces: bool
    notes: str


def parse_case_metadata(case_dir: Path) -> tuple[str, str, str, str]:
    """Extract ``(suite, service, fault, source_case)`` from a case directory path.

    Supports both flat Hugging Face names (``re2tt_ts-order-service_cpu_1``) and
    nested archive layouts (``RE2-TT/ts-order-service_cpu/1``).

    Args:
        case_dir: Directory containing ``logs.parquet`` and ``inject_time.txt``.

    Returns:
        Tuple of ``(suite, service, fault, source_case)``.
    """
    name = case_dir.name
    flat_match = re.match(r"^(re[23][a-z]+)_(.+?)_([a-z0-9-]+)_(\d+)$", name, re.IGNORECASE)
    if flat_match:
        suite = flat_match.group(1).lower()
        service = flat_match.group(2)
        fault = flat_match.group(3).lower()
        return suite, service, fault, name

    # Fallback for nested layouts like RE2-TT/<service>_<fault>/<instance>
    parent_name = case_dir.parent.name
    grandparent_name = case_dir.parent.parent.name
    suite = grandparent_name.lower().replace("-", "")
    if "_" in parent_name:
        service, fault = parent_name.rsplit("_", 1)
    else:
        service, fault = parent_name, "unknown"
    source_case = f"{suite}_{service}_{fault}_{name}"
    return suite, service, fault.lower(), source_case


def detect_epoch_scale(sample_value: int) -> int:
    """Infer divisor needed to normalize an integer Unix timestamp to seconds."""
    abs_val = abs(sample_value)
    if abs_val >= 10**17:
        return 10**9  # nanoseconds
    if abs_val >= 10**14:
        return 10**6  # microseconds
    if abs_val >= 10**11:
        return 10**3  # milliseconds
    return 1  # seconds


def normalize_timestamp_array(column: pa.Array | pa.ChunkedArray) -> pa.Array:
    """Convert any Arrow timestamp, numeric epoch, or ISO string column to Unix epoch seconds."""
    arr = column.combine_chunks() if isinstance(column, pa.ChunkedArray) else column

    if pa.types.is_timestamp(arr.type):
        return pc.cast(pc.cast(arr, pa.timestamp("s", tz="UTC")), pa.int64())

    if pa.types.is_floating(arr.type) or pa.types.is_integer(arr.type):
        int_arr = pc.cast(arr, pa.int64(), safe=False)
        valid = pc.drop_null(int_arr)
        if len(valid) == 0:
            return int_arr
        divisor = detect_epoch_scale(int(valid[0].as_py()))
        if divisor == 1:
            return int_arr
        return pc.divide(int_arr, pa.scalar(divisor, type=pa.int64()))

    # ISO-8601 or numeric string fallback
    parsed_epochs: list[int | None] = []
    for raw in arr.to_pylist():
        if raw is None:
            parsed_epochs.append(None)
            continue
        text = str(raw).strip()
        if text.isdigit():
            val = int(text)
            parsed_epochs.append(val // detect_epoch_scale(val))
        else:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            parsed_epochs.append(int(dt.timestamp()))
    return pa.array(parsed_epochs, type=pa.int64())


def _pick_column(table: pa.Table, candidates: tuple[str, ...]) -> pa.ChunkedArray | None:
    """Return the first matching column from ``table`` (case-insensitive)."""
    lower_map = {name.lower(): name for name in table.column_names}
    for candidate in candidates:
        if candidate.lower() in lower_map:
            return table.column(lower_map[candidate.lower()])
    return None


def _as_string_array(column: pa.ChunkedArray | None, length: int, default: str = "") -> pa.Array:
    """Cast an optional column to non-null Arrow string array."""
    if column is None:
        return pa.array([default] * length, type=pa.string())
    casted = pc.cast(column.combine_chunks(), pa.string(), safe=False)
    return pc.fill_null(casted, default)


def _as_float_array(column: pa.ChunkedArray | None, length: int, default: float = 0.0) -> pa.Array:
    """Cast an optional column to non-null Arrow float64 array."""
    if column is None:
        return pa.array([default] * length, type=pa.float64())
    casted = pc.cast(column.combine_chunks(), pa.float64(), safe=False)
    return pc.fill_null(casted, default)


def normalize_logs_table(table: pa.Table, time_shift_seconds: int) -> pa.Table:
    """Normalize a raw RCAEval logs table into the canonical zero-leakage schema.

    Args:
        table: Raw PyArrow table loaded from ``logs.parquet``.
        time_shift_seconds: Integer offset added to every timestamp to align onto
            the synthetic continuous timeline.

    Returns:
        PyArrow table strictly matching ``LOGS_SCHEMA``.

    Raises:
        ValueError: If no timestamp or message column can be found.
    """
    n_rows = table.num_rows
    ts_col = _pick_column(table, ("timestamp", "time", "ts", "datetime"))
    msg_col = _pick_column(table, ("message", "msg", "body", "log", "content"))
    if ts_col is None or msg_col is None:
        raise ValueError(f"Logs table missing required timestamp/message columns: {table.column_names}")

    epochs = normalize_timestamp_array(ts_col)
    shifted = pc.add(pc.fill_null(epochs, 0), pa.scalar(time_shift_seconds, type=pa.int64()))
    ts_utc = pc.cast(shifted, pa.timestamp("s", tz="UTC"))

    container_col = _pick_column(table, ("container_name", "service_name", "service", "pod_name", "component"))
    container_arr = _as_string_array(container_col, n_rows, default="unknown")
    message_arr = _as_string_array(msg_col, n_rows, default="")

    # Preserve level / stack_trace inside message text if RE3 splits them out
    level_col = _pick_column(table, ("level", "severity", "severity_text"))
    stack_col = _pick_column(table, ("stack_trace", "stacktrace"))
    if level_col is not None or stack_col is not None:
        levels = _as_string_array(level_col, n_rows, default="").to_pylist()
        stacks = _as_string_array(stack_col, n_rows, default="").to_pylist()
        merged: list[str] = []
        for msg, lvl, stack in zip(message_arr.to_pylist(), levels, stacks, strict=True):
            parts = [p for p in (f"[{lvl}]" if lvl else "", msg, stack) if p]
            merged.append(" ".join(parts))
        message_arr = pa.array(merged, type=pa.string())

    return pa.Table.from_arrays([ts_utc, container_arr, message_arr], schema=LOGS_SCHEMA)


def normalize_traces_table(table: pa.Table, time_shift_seconds: int) -> pa.Table:
    """Normalize a raw RCAEval traces table into the canonical zero-leakage schema.

    Args:
        table: Raw PyArrow table loaded from ``traces.parquet``.
        time_shift_seconds: Integer offset added to every timestamp.

    Returns:
        PyArrow table strictly matching ``TRACES_SCHEMA``.

    Raises:
        ValueError: If no timestamp column is found.
    """
    n_rows = table.num_rows
    # Prefer numeric epoch columns (RCAEval traces.parquet stores an HH:MM string in `time`
    # alongside true epoch timestamps in `startTimeMillis` / `startTime`).
    ts_col = _pick_column(table, ("startTimeMillis", "startTime", "timestamp", "start_time", "time"))
    if ts_col is None:
        raise ValueError(f"Traces table missing required timestamp column: {table.column_names}")

    epochs = normalize_timestamp_array(ts_col)
    shifted = pc.add(pc.fill_null(epochs, 0), pa.scalar(time_shift_seconds, type=pa.int64()))
    ts_utc = pc.cast(shifted, pa.timestamp("s", tz="UTC"))

    trace_id = _as_string_array(_pick_column(table, ("trace_id", "traceID", "traceId")), n_rows)
    span_id = _as_string_array(_pick_column(table, ("span_id", "spanID", "spanId")), n_rows)
    parent_id = _as_string_array(_pick_column(table, ("parent_span_id", "parentSpanID", "parentSpanId")), n_rows)
    service = _as_string_array(_pick_column(table, ("service_name", "serviceName", "service", "component")), n_rows)

    duration_col = _pick_column(table, ("duration_ms", "duration", "latency_ms"))
    duration = _as_float_array(duration_col, n_rows, default=0.0)
    # Jaeger-exported RCAEval traces store `startTime` and `duration` in microseconds.
    start_time_col = _pick_column(table, ("startTime",))
    jaeger_microseconds = False
    if start_time_col is not None and n_rows > 0:
        valid_st = pc.drop_null(start_time_col.combine_chunks())
        if len(valid_st) > 0 and pa.types.is_integer(valid_st.type):
            jaeger_microseconds = detect_epoch_scale(int(valid_st[0].as_py())) == 10**6
    if n_rows > 0:
        p95_val = pc.quantile(duration, q=0.95)[0].as_py()
        if jaeger_microseconds or (p95_val is not None and float(p95_val) > 5000.0):
            duration = pc.divide(duration, pa.scalar(1000.0, type=pa.float64()))

    status = _as_string_array(
        _pick_column(table, ("status_code", "statusCode", "http_status_code", "status")),
        n_rows,
        default="0",
    )
    # Prefer non-empty operationName over methodName (methodName is often all-null in Train Ticket)
    op_col = _pick_column(table, ("operationName", "operation_name"))
    meth_col = _pick_column(table, ("methodName", "method_name", "name"))
    if op_col is not None and pc.count(op_col).as_py() > 0:
        method = _as_string_array(op_col, n_rows)
    else:
        method = _as_string_array(meth_col, n_rows)

    return pa.Table.from_arrays(
        [ts_utc, trace_id, span_id, parent_id, service, duration, status, method],
        schema=TRACES_SCHEMA,
    )


def discover_case_dirs(raw_dir: Path, suites: tuple[str, ...] = ("re2tt", "re3tt")) -> list[Path]:
    """Find all downloaded RCAEval case directories matching the requested suites."""
    normalized_suites = tuple(s.lower().replace("-", "") for s in suites)
    cases: list[Path] = []
    for logs_path in sorted(raw_dir.rglob("logs.parquet")):
        case_dir = logs_path.parent
        inject_path = case_dir / "inject_time.txt"
        if not inject_path.exists():
            continue
        suite, _, _, _ = parse_case_metadata(case_dir)
        if any(suite.startswith(target) for target in normalized_suites):
            cases.append(case_dir)
    return cases


def _read_inject_time(case_dir: Path) -> int:
    """Read and normalize ``inject_time.txt`` to integer Unix seconds."""
    raw = int((case_dir / "inject_time.txt").read_text(encoding="utf-8").strip())
    return raw // detect_epoch_scale(raw)


def audit_case(case_dir: Path) -> CaseAuditResult:
    """Evaluate whether a single RCAEval case has observable signal in logs or traces.

    Compares pre-injection vs. post-injection log error keyword rates, trace
    non-2xx/non-zero status rates, and trace p95 latency.

    Args:
        case_dir: Path to one RCAEval case directory.

    Returns:
        ``CaseAuditResult`` summarizing pre/post signal shifts and observability verdict.
    """
    suite, service, fault, source_case = parse_case_metadata(case_dir)
    inject_epoch = _read_inject_time(case_dir)

    logs_raw = pq.read_table(case_dir / "logs.parquet")
    logs = normalize_logs_table(logs_raw, time_shift_seconds=0)
    log_epochs = pc.cast(logs.column("timestamp"), pa.int64()).to_pylist()
    log_containers = logs.column("container_name").to_pylist()
    log_messages = logs.column("message").to_pylist()

    pre_logs = [m for ts, m in zip(log_epochs, log_messages, strict=True) if ts < inject_epoch]
    post_logs = [m for ts, m in zip(log_epochs, log_messages, strict=True) if ts >= inject_epoch]

    pre_err = sum(1 for m in pre_logs if ERROR_LOG_PATTERN.search(m)) / max(len(pre_logs), 1)
    post_err = sum(1 for m in post_logs if ERROR_LOG_PATTERN.search(m)) / max(len(post_logs), 1)

    svc_lower = service.lower()
    svc_pre_logs = [
        m
        for ts, c, m in zip(log_epochs, log_containers, log_messages, strict=True)
        if ts < inject_epoch and svc_lower in c.lower()
    ]
    svc_post_logs = [
        m
        for ts, c, m in zip(log_epochs, log_containers, log_messages, strict=True)
        if ts >= inject_epoch and svc_lower in c.lower()
    ]
    svc_pre_err = sum(1 for m in svc_pre_logs if ERROR_LOG_PATTERN.search(m)) / max(len(svc_pre_logs), 1)
    svc_post_err = sum(1 for m in svc_post_logs if ERROR_LOG_PATTERN.search(m)) / max(len(svc_post_logs), 1)

    trace_rows = 0
    pre_trace_err = 0.0
    post_trace_err = 0.0
    pre_p95 = 0.0
    post_p95 = 0.0
    svc_pre_p95 = 0.0
    svc_post_p95 = 0.0

    traces_path = case_dir / "traces.parquet"
    if traces_path.exists():
        traces = normalize_traces_table(pq.read_table(traces_path), time_shift_seconds=0)
        trace_rows = traces.num_rows
        t_epochs = pc.cast(traces.column("timestamp"), pa.int64()).to_pylist()
        t_services = traces.column("service_name").to_pylist()
        t_durations = traces.column("duration_ms").to_pylist()
        t_statuses = traces.column("status_code").to_pylist()

        pre_t = [(d, s) for ts, d, s in zip(t_epochs, t_durations, t_statuses, strict=True) if ts < inject_epoch]
        post_t = [(d, s) for ts, d, s in zip(t_epochs, t_durations, t_statuses, strict=True) if ts >= inject_epoch]

        def _is_err_status(code: str) -> bool:
            c = code.strip().upper()
            return c.startswith("5") or c in {"ERROR", "ERR", "FAILED", "INTERNAL", "DEADLINE_EXCEEDED", "2"}

        pre_trace_err = sum(1 for _, s in pre_t if _is_err_status(s)) / max(len(pre_t), 1)
        post_trace_err = sum(1 for _, s in post_t if _is_err_status(s)) / max(len(post_t), 1)

        if pre_t:
            sorted_pre = sorted(d for d, _ in pre_t)
            pre_p95 = sorted_pre[int(0.95 * (len(sorted_pre) - 1))]
        if post_t:
            sorted_post = sorted(d for d, _ in post_t)
            post_p95 = sorted_post[int(0.95 * (len(sorted_post) - 1))]

        svc_pre_d = sorted(
            d
            for ts, svc, d in zip(t_epochs, t_services, t_durations, strict=True)
            if ts < inject_epoch and svc_lower in svc.lower()
        )
        svc_post_d = sorted(
            d
            for ts, svc, d in zip(t_epochs, t_services, t_durations, strict=True)
            if ts >= inject_epoch and svc_lower in svc.lower()
        )
        if svc_pre_d:
            svc_pre_p95 = svc_pre_d[int(0.95 * (len(svc_pre_d) - 1))]
        if svc_post_d:
            svc_post_p95 = svc_post_d[int(0.95 * (len(svc_post_d) - 1))]

    # Observability heuristic: checks both cluster-wide and target-service shifts
    # (target-service checks avoid 40-service background noise hiding a real fault).
    reasons: list[str] = []
    if post_err > pre_err + 0.005 or (pre_err > 0 and post_err >= pre_err * 1.5):
        reasons.append(f"global_log_err {pre_err:.2%}->{post_err:.2%}")
    if svc_post_logs and (svc_post_err > svc_pre_err + 0.02 or (svc_pre_err > 0 and svc_post_err >= svc_pre_err * 1.5)):
        reasons.append(f"svc_log_err {svc_pre_err:.2%}->{svc_post_err:.2%}")
    if post_trace_err > pre_trace_err + 0.005 or (pre_trace_err > 0 and post_trace_err >= pre_trace_err * 1.5):
        reasons.append(f"trace_err {pre_trace_err:.2%}->{post_trace_err:.2%}")
    if pre_p95 > 0 and post_p95 >= pre_p95 * 1.5 and (post_p95 - pre_p95) >= 10.0:
        reasons.append(f"global_p95 {pre_p95:.1f}ms->{post_p95:.1f}ms")
    if svc_pre_p95 > 0 and svc_post_p95 >= svc_pre_p95 * 1.5 and (svc_post_p95 - svc_pre_p95) >= 10.0:
        reasons.append(f"svc_p95 {svc_pre_p95:.1f}ms->{svc_post_p95:.1f}ms")

    observable = len(reasons) > 0
    notes = "; ".join(reasons) if reasons else "weak/no clear shift in logs or traces (likely metrics-only)"

    return CaseAuditResult(
        source_case=source_case,
        suite=suite,
        service=service,
        fault=fault,
        log_rows=logs.num_rows,
        trace_rows=trace_rows,
        pre_error_rate=pre_err,
        post_error_rate=post_err,
        pre_trace_error_rate=pre_trace_err,
        post_trace_error_rate=post_trace_err,
        pre_p95_duration_ms=pre_p95,
        post_p95_duration_ms=post_p95,
        observable_in_logs_traces=observable,
        notes=notes,
    )


def download_rcaeval(raw_dir: Path, suites: tuple[str, ...] = ("re2tt", "re3tt")) -> Path:
    """Download selected Train Ticket suites from ``phamquiluan/RCAEval`` on Hugging Face."""
    from huggingface_hub import snapshot_download

    raw_dir.mkdir(parents=True, exist_ok=True)
    patterns: list[str] = []
    for suite in suites:
        clean = suite.lower().replace("-", "")
        dashed = f"{clean[:3].upper()}-{clean[3:].upper()}"
        patterns.extend([f"*{clean}*/logs.parquet", f"*{clean}*/traces.parquet", f"*{clean}*/inject_time.txt"])
        patterns.extend(
            [f"*{dashed}*/**/logs.parquet", f"*{dashed}*/**/traces.parquet", f"*{dashed}*/**/inject_time.txt"]
        )

    snapshot_download(
        repo_id=RCAEVAL_REPO_ID,
        repo_type="dataset",
        allow_patterns=patterns,
        local_dir=str(raw_dir),
    )
    return raw_dir


def stitch_dataset(
    raw_dir: Path,
    output_dir: Path,
    suites: tuple[str, ...] = ("re2tt", "re3tt"),
    gap_seconds: int = DEFAULT_GAP_SECONDS,
    base_epoch: int = DEFAULT_BASE_EPOCH,
    max_cases: int | None = None,
) -> list[Incident]:
    """Stitch RCAEval cases onto a single zero-leakage continuous timeline.

    All cases are included in the stitched Parquet corpus (providing realistic
    background data volume), while each entry in ``incidents.json`` carries an
    ``observable_in_logs_traces`` flag so evaluation targets only solvable cases.

    Args:
        raw_dir: Directory containing downloaded RCAEval case folders.
        output_dir: Destination directory. Writes ``stitched/logs.parquet``,
            ``stitched/traces.parquet``, and ``incidents.json``.
        suites: RCAEval suite prefixes to include.
        gap_seconds: Clean empty gap inserted between adjacent incidents.
        base_epoch: Synthetic start timestamp (Unix seconds, UTC).
        max_cases: Optional limit for fast local smoke builds.

    Returns:
        List of ``Incident`` descriptors written to ``output_dir / "incidents.json"``.
    """
    case_dirs = discover_case_dirs(raw_dir, suites=suites)
    if not case_dirs:
        raise FileNotFoundError(f"No RCAEval cases found under {raw_dir} for suites={suites}")
    if max_cases is not None:
        case_dirs = case_dirs[:max_cases]

    stitched_dir = output_dir / "stitched"
    stitched_dir.mkdir(parents=True, exist_ok=True)
    logs_out = stitched_dir / "logs.parquet"
    traces_out = stitched_dir / "traces.parquet"

    incidents: list[Incident] = []
    cursor_epoch = base_epoch

    logs_writer = pq.ParquetWriter(logs_out, LOGS_SCHEMA, compression="zstd")
    traces_writer = pq.ParquetWriter(traces_out, TRACES_SCHEMA, compression="zstd")
    try:
        for idx, case_dir in enumerate(case_dirs, start=1):
            audit = audit_case(case_dir)
            inject_epoch = _read_inject_time(case_dir)

            logs_raw = pq.read_table(case_dir / "logs.parquet")
            logs_unshifted = normalize_logs_table(logs_raw, time_shift_seconds=0)
            log_epochs = pc.cast(logs_unshifted.column("timestamp"), pa.int64())

            min_epoch = int(pc.min(log_epochs).as_py() or inject_epoch)
            max_epoch = int(pc.max(log_epochs).as_py() or inject_epoch)

            traces_path = case_dir / "traces.parquet"
            traces_raw = pq.read_table(traces_path) if traces_path.exists() else None
            if traces_raw is not None and traces_raw.num_rows > 0:
                traces_unshifted = normalize_traces_table(traces_raw, time_shift_seconds=0)
                trace_epochs = pc.cast(traces_unshifted.column("timestamp"), pa.int64())
                min_epoch = min(min_epoch, int(pc.min(trace_epochs).as_py() or min_epoch))
                max_epoch = max(max_epoch, int(pc.max(trace_epochs).as_py() or max_epoch))

            shift = cursor_epoch - min_epoch
            logs_shifted = normalize_logs_table(logs_raw, time_shift_seconds=shift)
            logs_writer.write_table(logs_shifted)

            if traces_raw is not None and traces_raw.num_rows > 0:
                traces_shifted = normalize_traces_table(traces_raw, time_shift_seconds=shift)
                traces_writer.write_table(traces_shifted)

            shifted_start = min_epoch + shift
            shifted_end = max_epoch + shift
            shifted_inject = inject_epoch + shift
            alert_dt = datetime.fromtimestamp(shifted_inject + ALERT_LAG_SECONDS, tz=UTC)

            incidents.append(
                Incident(
                    incident_id=f"inc_{idx:03d}",
                    suite=audit.suite,
                    source_case=audit.source_case,
                    ground_truth_service=audit.service,
                    ground_truth_fault=audit.fault,
                    alert_time_utc=alert_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    inject_time_epoch=shifted_inject,
                    window_start_epoch=shifted_start,
                    window_end_epoch=shifted_end,
                    observable_in_logs_traces=audit.observable_in_logs_traces,
                    audit_notes=audit.notes,
                )
            )
            cursor_epoch = shifted_end + gap_seconds
    finally:
        logs_writer.close()
        traces_writer.close()

    verify_no_leakage(stitched_dir, incidents)

    manifest_path = output_dir / "incidents.json"
    manifest_path.write_text(
        json.dumps([inc.to_dict() for inc in incidents], indent=2),
        encoding="utf-8",
    )
    return incidents


def verify_no_leakage(stitched_dir: Path, incidents: list[Incident]) -> None:
    """Assert that stitched Parquet files contain no ground-truth label columns or filenames.

    Raises:
        RuntimeError: If unexpected columns or source case names appear in stitched outputs.
    """
    logs_meta = pq.read_schema(stitched_dir / "logs.parquet")
    traces_meta = pq.read_schema(stitched_dir / "traces.parquet")

    if logs_meta.names != LOGS_SCHEMA.names:
        raise RuntimeError(f"Unexpected columns in stitched logs.parquet: {logs_meta.names}")
    if traces_meta.names != TRACES_SCHEMA.names:
        raise RuntimeError(f"Unexpected columns in stitched traces.parquet: {traces_meta.names}")

    forbidden = {inc.source_case for inc in incidents}
    # Check distinct container_name / service_name values for accidental leakage
    containers = set(pq.read_table(stitched_dir / "logs.parquet", columns=["container_name"])[0].unique().to_pylist())
    leaked_containers = containers.intersection(forbidden)
    if leaked_containers:
        raise RuntimeError(f"Data leakage detected in container_name: {leaked_containers}")

    # Verify non-overlapping incident windows with positive gap
    ordered = sorted(incidents, key=lambda inc: inc.window_start_epoch)
    for prev, curr in zip(ordered, ordered[1:], strict=False):
        if curr.window_start_epoch <= prev.window_end_epoch:
            raise RuntimeError(
                f"Overlapping stitched windows: {prev.incident_id} ends at {prev.window_end_epoch}, "
                f"{curr.incident_id} starts at {curr.window_start_epoch}"
            )
