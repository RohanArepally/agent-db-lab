"""Unit tests for query classification, template uniqueness, overlap, and flag tagging."""

from __future__ import annotations

from agent_db_lab.analysis import (
    annotate_run_trace,
    classify_query_intent,
    classify_text_predicate,
    compute_unique_template_ratio,
    detect_target_table,
    extract_time_window_bounds,
    windows_overlap,
)
from agent_db_lab.models import ExplainIndexSummary, QueryRecord, QueryTelemetry, RunTrace, TableStats, TurnRecord


def test_classifiers_and_table_detection() -> None:
    assert detect_target_table("SELECT count() FROM logs WHERE message ILIKE '%err%'") == "logs"
    assert detect_target_table("SELECT * FROM logs JOIN traces ON logs.timestamp = traces.timestamp") == "both"
    assert detect_target_table("SELECT * FROM system.parts") == "system"

    assert classify_text_predicate("SELECT * FROM logs WHERE hasToken(message, 'timeout')") == "explicit_token_fn"
    assert classify_text_predicate("SELECT * FROM logs WHERE message ILIKE '%timeout%'") == "like_ilike"
    assert classify_text_predicate("SELECT * FROM logs WHERE match(message, '50[0-9]')") == "regex_match"
    assert classify_text_predicate("SELECT count() FROM logs") == "none"

    assert classify_query_intent("SHOW TABLES") == "schema_probe"
    assert classify_query_intent("SELECT * FROM logs LIMIT 5") == "schema_probe"
    assert classify_query_intent("SELECT * FROM traces WHERE trace_id = 'abc'") == "trace_lookup"
    assert classify_query_intent("SELECT container_name, count() FROM logs GROUP BY 1") == "aggregation"
    assert classify_query_intent("SELECT * FROM logs WHERE message ILIKE '%err%' LIMIT 50") == "broad_text_search"


def test_time_window_overlap_and_template_uniqueness() -> None:
    w1 = extract_time_window_bounds(
        "SELECT * FROM logs WHERE timestamp BETWEEN '2026-01-01 14:00:00' AND '2026-01-01 14:30:00'"
    )
    w2 = extract_time_window_bounds(
        "SELECT * FROM logs WHERE timestamp >= '2026-01-01 14:10:00' AND timestamp <= '2026-01-01 14:20:00'"
    )
    w3 = extract_time_window_bounds(
        "SELECT * FROM logs WHERE timestamp BETWEEN '2026-01-01 16:00:00' AND '2026-01-01 16:15:00'"
    )
    assert windows_overlap(w1, w2) is True
    assert windows_overlap(w1, w3) is False

    # 15 nearly identical lines differing only by UUID/timestamp/number -> DUPE_FLOOD (< 0.25 unique)
    preview_lines = ["timestamp | message", "-------------------"]
    for i in range(15):
        preview_lines.append(
            f"2026-01-01 14:12:{i:02d} | ERROR request 123e4567-e89b-12d3-a456-4266141740{i:02d} failed on port {8000 + i}"
        )
    preview_lines.append("\n(15 rows)")
    uniq_count, uniq_ratio = compute_unique_template_ratio("\n".join(preview_lines), rows_shown=15)
    assert uniq_count == 1
    assert uniq_ratio is not None and uniq_ratio < 0.1


def test_annotate_run_trace_flags_like_rescued_rescan_and_index_miss() -> None:
    q1 = QueryRecord(
        query_id="q1",
        turn_idx=1,
        call_idx_in_turn=0,
        batch_size=1,
        sql="SELECT * FROM logs WHERE timestamp BETWEEN '2026-01-01 14:00:00' AND '2026-01-01 14:30:00' AND message ILIKE '%timeout%' LIMIT 20",
        started_at_utc="2026-01-01T14:35:00Z",
        db_wall_ms=42.0,
        rows_returned=15,
        rows_shown=15,
        truncated=False,
        result_preview="timestamp | message\n---\n"
        + "\n".join(f"2026-01-01 14:12:{i:02d} | ERROR timeout {i}" for i in range(15)),
        telemetry=QueryTelemetry(
            query_duration_ms=40.0,
            read_rows=5000,
            read_bytes=500_000,
            explain=ExplainIndexSummary(
                raw_explain="...",
                primary_key_used=True,
                secondary_indexes_used=["msg_text"],
                selected_granules=10,
                total_granules=1000,
            ),
        ),
    )
    q2 = QueryRecord(
        query_id="q2",
        turn_idx=2,
        call_idx_in_turn=0,
        batch_size=2,
        sql="SELECT * FROM logs WHERE timestamp BETWEEN '2026-01-01 14:10:00' AND '2026-01-01 14:20:00' AND match(message, 'timeout.*shard')",
        started_at_utc="2026-01-01T14:35:10Z",
        db_wall_ms=900.0,
        rows_returned=0,
        rows_shown=0,
        truncated=False,
        result_preview="(0 rows returned)",
        telemetry=QueryTelemetry(
            query_duration_ms=890.0,
            read_rows=900_000,
            read_bytes=95_000_000,
            explain=ExplainIndexSummary(
                raw_explain="...",
                primary_key_used=False,
                secondary_indexes_used=[],
                selected_granules=950,
                total_granules=1000,
            ),
        ),
    )
    trace = RunTrace(
        run_id="r1",
        experiment_name="exp",
        incident_id="inc_001",
        engine="clickhouse",
        schema_variant="indexed",
        prompt_variant="neutral",
        model="gpt-4.1",
        seed=0,
        alert_time_utc="2026-01-01 14:14:00",
        started_at_utc="2026-01-01T14:35:00Z",
        total_wall_ms=5000.0,
        total_llm_ms=4000.0,
        total_db_ms=942.0,
        final_response="Root cause: ts-order-service",
        ground_truth_service="ts-order-service",
        ground_truth_fault="delay",
        mentioned_ground_truth_service=True,
        table_stats={
            "logs": TableStats(
                database="bench_indexed",
                table="logs",
                total_rows=1_000_000,
                total_bytes_on_disk=10_000_000,
                total_uncompressed_bytes=100_000_000,
                total_granules=1000,
            )
        },
        turns=[
            TurnRecord(1, 2000.0, 42.0, False, "", 1000, 0, 100, 500, [q1]),
            TurnRecord(2, 2000.0, 900.0, True, "", 1500, 800, 120, 20, [q2]),
        ],
    )

    annotate_run_trace(trace)
    assert "LIKE_RESCUED" in q1.flags
    assert "DUPE_FLOOD" in q1.flags
    assert q1.projected_50tb_cold_scan_gb == 30.0  # 1% of 3000 GB

    assert "PARALLEL" in q2.flags
    assert "ZERO_ROWS" in q2.flags
    assert "RE_SCAN" in q2.flags
    assert "FULL_SCAN" in q2.flags
    assert "INDEX_MISS" in q2.flags
    assert q2.projected_50tb_cold_scan_gb == 2850.0


def test_limit_short_circuit_is_not_flagged_as_full_scan() -> None:
    q = QueryRecord(
        query_id="q_short",
        turn_idx=1,
        call_idx_in_turn=0,
        batch_size=1,
        sql="SELECT * FROM logs LIMIT 50",
        started_at_utc="2026-01-01T14:35:00Z",
        db_wall_ms=8.0,
        rows_returned=50,
        rows_shown=50,
        truncated=False,
        result_preview="timestamp | message\n---\nrow1",
        telemetry=QueryTelemetry(
            query_duration_ms=7.0,
            read_rows=8_192,
            read_bytes=1_200_000,
            explain=ExplainIndexSummary(
                raw_explain="PrimaryKey\nCondition: true\nGranules: 1000/1000",
                primary_key_used=False,
                secondary_indexes_used=[],
                selected_granules=1000,
                total_granules=1000,
            ),
        ),
    )
    trace = RunTrace(
        run_id="r_short",
        experiment_name="exp",
        incident_id="inc_001",
        engine="clickhouse",
        schema_variant="raw",
        prompt_variant="neutral",
        model="gpt-6.2-sol",
        seed=0,
        alert_time_utc="2026-01-01 14:14:00",
        started_at_utc="2026-01-01T14:35:00Z",
        total_wall_ms=1000.0,
        total_llm_ms=990.0,
        total_db_ms=8.0,
        final_response="done",
        ground_truth_service="ts-order-service",
        ground_truth_fault="delay",
        mentioned_ground_truth_service=False,
        table_stats={
            "logs": TableStats("bench_raw", "logs", 10_000_000, 50_000_000, 500_000_000, 1000),
        },
        turns=[TurnRecord(1, 990.0, 8.0, False, "", 200, 0, 50, 100, [q])],
    )
    annotate_run_trace(trace)
    assert "FULL_SCAN" not in q.flags


def test_dupe_flood_ignores_aggregations_and_rescan_crosses_table_alternation() -> None:
    q_agg = QueryRecord(
        query_id="q_agg",
        turn_idx=1,
        call_idx_in_turn=0,
        batch_size=2,
        sql="SELECT toStartOfMinute(timestamp) m, count() FROM logs WHERE timestamp BETWEEN '2026-01-01 14:00:00' AND '2026-01-01 14:20:00' GROUP BY m",
        started_at_utc="2026-01-01T14:35:00Z",
        db_wall_ms=12.0,
        rows_returned=20,
        rows_shown=20,
        truncated=False,
        result_preview="m | count()\n---\n" + "\n".join(f"2026-01-01 14:{i:02d}:00 | {100 + i}" for i in range(20)),
    )
    q_traces = QueryRecord(
        query_id="q_tr",
        turn_idx=1,
        call_idx_in_turn=1,
        batch_size=2,
        sql="SELECT service_name, count() FROM traces WHERE timestamp BETWEEN '2026-01-01 14:00:00' AND '2026-01-01 14:20:00' GROUP BY 1",
        started_at_utc="2026-01-01T14:35:00Z",
        db_wall_ms=9.0,
        rows_returned=5,
        rows_shown=5,
        truncated=False,
    )
    # Turn 2 queries logs again after Turn 1 also queried traces -> should still flag RE_SCAN!
    q_zoom = QueryRecord(
        query_id="q_zoom",
        turn_idx=2,
        call_idx_in_turn=0,
        batch_size=1,
        sql="SELECT timestamp, message FROM logs WHERE timestamp BETWEEN '2026-01-01 14:05:00' AND '2026-01-01 14:10:00' ORDER BY timestamp LIMIT 20",
        started_at_utc="2026-01-01T14:35:05Z",
        db_wall_ms=8.0,
        rows_returned=5,
        rows_shown=5,
        truncated=False,
    )
    trace = RunTrace(
        run_id="r_alt",
        experiment_name="exp",
        incident_id="inc_001",
        engine="clickhouse_mcp",
        schema_variant="indexed",
        prompt_variant="neutral",
        model="gpt-6.2-sol",
        seed=0,
        alert_time_utc="2026-01-01 14:14:00",
        started_at_utc="2026-01-01T14:35:00Z",
        total_wall_ms=1000.0,
        total_llm_ms=900.0,
        total_db_ms=20.0,
        final_response="done",
        ground_truth_service="ts-order-service",
        ground_truth_fault="delay",
        mentioned_ground_truth_service=False,
        table_stats={},
        turns=[
            TurnRecord(1, 500.0, 12.0, True, "", 100, 0, 50, 100, [q_agg, q_traces]),
            TurnRecord(2, 400.0, 8.0, False, "", 200, 100, 50, 100, [q_zoom]),
        ],
    )
    annotate_run_trace(trace)
    assert "DUPE_FLOOD" not in q_agg.flags
    assert q_zoom.window_overlap_prev is True
    assert "RE_SCAN" in q_zoom.flags
    assert classify_query_intent("MCP: list_tables(database='observability')") == "schema_probe"
    assert detect_target_table("MCP: list_databases()") == "system"
