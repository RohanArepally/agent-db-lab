"""Unit tests for Parquet trace consolidation and single-file HTML trace viewer."""

from __future__ import annotations

from pathlib import Path

import duckdb

from agent_db_lab.models import ExplainIndexSummary, QueryRecord, QueryTelemetry, RunTrace, TurnRecord
from agent_db_lab.viewer import build_html_report, export_traces_parquet


def test_export_parquet_and_html_viewer_escapes_script_tags(tmp_path: Path) -> None:
    malicious_preview = "</script><script>alert('xss')</script>"
    query = QueryRecord(
        query_id="r1_t01_c00",
        turn_idx=1,
        call_idx_in_turn=0,
        batch_size=1,
        sql="SELECT * FROM logs WHERE message ILIKE '%err%' LIMIT 5",
        started_at_utc="2026-01-01T00:15:00Z",
        db_wall_ms=33.0,
        rows_returned=1,
        rows_shown=1,
        truncated=False,
        result_preview=malicious_preview,
        telemetry=QueryTelemetry(
            query_duration_ms=30.0,
            read_rows=100,
            read_bytes=12_000,
            explain=ExplainIndexSummary(
                raw_explain="PrimaryKey", primary_key_used=False, selected_granules=10, total_granules=10
            ),
        ),
        target_table="logs",
        query_intent="broad_text_search",
        text_predicate_style="like_ilike",
        flags=["FULL_SCAN", "INDEX_MISS"],
    )
    trace = RunTrace(
        run_id="r1",
        experiment_name="smoke",
        incident_id="inc_001",
        engine="clickhouse",
        schema_variant="raw",
        prompt_variant="neutral",
        model="gpt-4.1",
        seed=0,
        alert_time_utc="2026-01-01 00:12:00",
        started_at_utc="2026-01-01T00:15:00Z",
        total_wall_ms=2500.0,
        total_llm_ms=2467.0,
        total_db_ms=33.0,
        final_response="Suspected ts-order-service",
        ground_truth_service="ts-order-service",
        ground_truth_fault="f1",
        mentioned_ground_truth_service=True,
        turns=[TurnRecord(1, 2467.0, 33.0, False, "Checking errors.", 400, 0, 50, 40, [query])],
    )

    parquet_path = export_traces_parquet([trace], tmp_path / "traces.parquet")
    rows = duckdb.sql(f"SELECT run_id, query_intent, flags FROM '{parquet_path}'").fetchall()
    assert rows == [("r1", "broad_text_search", "FULL_SCAN,INDEX_MISS")]

    html_path = build_html_report([trace], tmp_path / "report.html")
    html = html_path.read_text(encoding="utf-8")
    assert "agent-db-lab" in html
    assert "</script><script>alert" not in html
    assert "<\\/script>" in html
