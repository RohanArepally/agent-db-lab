"""Unit tests for RCAEval parsing, Phase 0 audit, and zero-leakage timeline stitching."""

from __future__ import annotations

import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from agent_db_lab.dataset import (
    ALERT_LAG_SECONDS,
    LOGS_SCHEMA,
    TRACES_SCHEMA,
    audit_case,
    normalize_timestamp_array,
    normalize_traces_table,
    parse_case_metadata,
    stitch_dataset,
    verify_no_leakage,
)


def _write_synthetic_case(
    base_dir: Path,
    case_name: str,
    *,
    start_ts: int,
    inject_ts: int,
    with_error_spike: bool,
) -> Path:
    case_dir = base_dir / case_name
    case_dir.mkdir(parents=True, exist_ok=True)
    (case_dir / "inject_time.txt").write_text(f"{inject_ts}\n", encoding="utf-8")

    log_timestamps = [start_ts + i * 10 for i in range(40)]
    messages = []
    for ts in log_timestamps:
        if with_error_spike and ts >= inject_ts:
            messages.append("ERROR connection pool exhausted on shard-2")
        else:
            messages.append("INFO request handled ok in 12ms")

    logs_table = pa.table(
        {
            "timestamp": pa.array(log_timestamps, type=pa.int64()),
            "container_name": pa.array(["ts-order-service"] * len(log_timestamps)),
            "message": pa.array(messages),
        }
    )
    pq.write_table(logs_table, case_dir / "logs.parquet")

    trace_table = pa.table(
        {
            "time": pa.array([start_ts + i * 20 for i in range(20)], type=pa.int64()),
            "traceID": pa.array([f"000trace{i:04d}" for i in range(20)]),
            "spanID": pa.array([f"span{i:04d}" for i in range(20)]),
            "parentSpanID": pa.array([""] * 20),
            "serviceName": pa.array(["ts-order-service"] * 20),
            "duration": pa.array(
                [1500.0 if (with_error_spike and start_ts + i * 20 >= inject_ts) else 25.0 for i in range(20)]
            ),
            "statusCode": pa.array(
                ["500" if (with_error_spike and start_ts + i * 20 >= inject_ts) else "200" for i in range(20)]
            ),
            "methodName": pa.array(["POST /order"] * 20),
        }
    )
    pq.write_table(trace_table, case_dir / "traces.parquet")
    return case_dir


def test_parse_case_metadata_flat_and_nested(tmp_path: Path) -> None:
    flat = tmp_path / "re2tt_ts-order-service_delay_2"
    assert parse_case_metadata(flat) == ("re2tt", "ts-order-service", "delay", "re2tt_ts-order-service_delay_2")

    nested = tmp_path / "RE3-TT" / "ts-auth-service_f1" / "1"
    assert parse_case_metadata(nested) == ("re3tt", "ts-auth-service", "f1", "re3tt_ts-auth-service_f1_1")


def test_normalize_timestamp_array_handles_units() -> None:
    sec = normalize_timestamp_array(pa.array([1_700_000_000], type=pa.int64())).to_pylist()
    ms = normalize_timestamp_array(pa.array([1_700_000_000_000], type=pa.int64())).to_pylist()
    us = normalize_timestamp_array(pa.array([1_700_000_000_000_000], type=pa.int64())).to_pylist()
    ns = normalize_timestamp_array(pa.array([1_700_000_000_000_000_000], type=pa.int64())).to_pylist()
    assert sec == ms == us == ns == [1_700_000_000]


def test_stitch_dataset_enforces_padding_and_zero_leakage(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw"
    out_dir = tmp_path / "processed"

    case_ok = _write_synthetic_case(
        raw_dir,
        "re3tt_ts-order-service_f1_1",
        start_ts=1_700_000_000,
        inject_ts=1_700_000_200,
        with_error_spike=True,
    )
    case_quiet = _write_synthetic_case(
        raw_dir,
        "re2tt_ts-user-service_cpu_1",
        start_ts=1_700_010_000,
        inject_ts=1_700_010_200,
        with_error_spike=False,
    )

    assert audit_case(case_ok).observable_in_logs_traces is True
    assert audit_case(case_quiet).observable_in_logs_traces is False

    incidents = stitch_dataset(raw_dir, out_dir, suites=("re2tt", "re3tt"), gap_seconds=7200)
    assert len(incidents) == 2

    # Clean 2-hour gap separates shifted incidents
    assert incidents[1].window_start_epoch - incidents[0].window_end_epoch == 7200
    assert incidents[0].incident_id == "inc_001"
    assert incidents[1].incident_id == "inc_002"

    # Alert time equals shifted inject_time + 120s
    from datetime import UTC, datetime

    expected_alert = datetime.fromtimestamp(incidents[0].inject_time_epoch + ALERT_LAG_SECONDS, tz=UTC).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    assert incidents[0].alert_time_utc == expected_alert

    # Verify stitched schemas contain zero leakage columns and manifest stays outside stitched/
    stitched_dir = out_dir / "stitched"
    assert not (stitched_dir / "incidents.json").exists()
    assert (out_dir / "incidents.json").exists()
    assert pq.read_schema(stitched_dir / "logs.parquet").names == LOGS_SCHEMA.names
    assert pq.read_schema(stitched_dir / "traces.parquet").names == TRACES_SCHEMA.names

    manifest_raw = json.loads((out_dir / "incidents.json").read_text(encoding="utf-8"))
    assert len(manifest_raw) == 2

    # Ensure verify_no_leakage catches injected case names if ever introduced
    bad_logs = pa.table(
        {
            "timestamp": pa.array([1_767_225_600], type=pa.timestamp("s", tz="UTC")),
            "container_name": pa.array([incidents[0].source_case]),
            "message": pa.array(["hello"]),
        }
    )
    pq.write_table(bad_logs, stitched_dir / "logs.parquet")
    with pytest.raises(RuntimeError, match="Data leakage"):
        verify_no_leakage(stitched_dir, incidents)


def test_normalize_traces_handles_jaeger_hhmm_time_and_null_method_name() -> None:
    jaeger_table = pa.table(
        {
            "time": pa.array(["21:12", "21:12"]),
            "traceID": pa.array(["abc", "abc"]),
            "spanID": pa.array(["s1", "s2"]),
            "parentSpanID": pa.array([None, "s1"], type=pa.string()),
            "serviceName": pa.array(["ts-auth-service", "ts-route-service"]),
            "methodName": pa.array([None, None], type=pa.string()),
            "operationName": pa.array(["POST /login", "GET /route"]),
            "startTimeMillis": pa.array([1_733_605_952_286, 1_733_605_953_000], type=pa.int64()),
            "startTime": pa.array([1_733_605_952_286_000, 1_733_605_953_000_000], type=pa.int64()),
            "duration": pa.array([207_907, 4_255], type=pa.int64()),
            "statusCode": pa.array([None, 500], type=pa.int64()),
        }
    )
    normalized = normalize_traces_table(jaeger_table, time_shift_seconds=100)
    assert normalized.schema == TRACES_SCHEMA
    assert normalized.column("method_name").to_pylist() == ["POST /login", "GET /route"]
    assert normalized.column("duration_ms").to_pylist() == pytest.approx([207.907, 4.255])
    assert normalized.column("status_code").to_pylist() == ["0", "500"]


def test_select_incidents_stratifies_across_suites_faults_and_services() -> None:
    from agent_db_lab.cli import _select_incidents
    from agent_db_lab.models import Incident

    def _inc(idx: int, suite: str, svc: str, fault: str) -> Incident:
        return Incident(
            f"inc_{idx:03d}", suite, f"{suite}_{svc}_{fault}_1", svc, fault, "2026-01-01 00:10:00", 100, 0, 200, True
        )

    pool = [
        _inc(1, "re2tt", "ts-auth-service", "cpu"),
        _inc(2, "re2tt", "ts-auth-service", "cpu"),
        _inc(3, "re2tt", "ts-order-service", "delay"),
        _inc(4, "re3tt", "ts-route-service", "f1"),
        _inc(5, "re3tt", "ts-travel-service", "f2"),
        _inc(6, "re2tt", "ts-food-service", "loss"),
    ]
    picked = _select_incidents(pool, limit=4, only_observable=True, suites=None)
    assert len(picked) == 4
    assert {p.suite for p in picked} == {"re2tt", "re3tt"}
    assert len({p.ground_truth_service for p in picked}) == 4
