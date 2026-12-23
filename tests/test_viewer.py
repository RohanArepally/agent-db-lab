"""Unit tests for SQL formatting, query captions, Parquet export, and static HTML trace viewer."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb

from agent_db_lab.models import ExplainIndexSummary, QueryRecord, QueryTelemetry, RunTrace, TurnRecord
from agent_db_lab.viewer import (
    build_html_report,
    build_static_site,
    describe_query,
    estimate_run_cost_usd,
    export_traces_parquet,
    format_sql,
)


def _sample_query(
    sql: str,
    *,
    query_id: str = "r1_t01_c00",
    target_table: str | None = "logs",
    query_intent: str = "broad_text_search",
    flags: list[str] | None = None,
    result_preview: str = "container_name | n\n------------------\nts-route-service | 12",
) -> QueryRecord:
    return QueryRecord(
        query_id=query_id,
        turn_idx=1,
        call_idx_in_turn=0,
        batch_size=1,
        sql=sql,
        started_at_utc="2026-01-01T00:15:00Z",
        db_wall_ms=33.0,
        rows_returned=1,
        rows_shown=1,
        truncated=False,
        result_preview=result_preview,
        telemetry=QueryTelemetry(
            query_duration_ms=30.0,
            read_rows=100,
            read_bytes=12_000,
            explain=ExplainIndexSummary(
                raw_explain="PrimaryKey", primary_key_used=False, selected_granules=10, total_granules=10
            ),
        ),
        target_table=target_table,
        query_intent=query_intent,
        text_predicate_style="like_ilike",
        flags=list(flags or []),
    )


def _sample_trace(
    *,
    run_id: str = "inc_048_s0",
    experiment_name: str = "experiment_primitives_512mb",
    incident_id: str = "inc_048",
    final_response: str = (
        "Root-cause service: ts-route-service. MongoDB socket exceptions dropped route lookups and caused 500s."
    ),
    result_preview: str = "container_name | n\n------------------\nts-route-service | 12",
) -> RunTrace:
    query = _sample_query(
        "SELECT container_name, count() n FROM observability.logs WHERE timestamp >= '2026-01-05 16:54:00' "
        "AND timestamp < '2026-01-05 17:03:00' AND match(message, ' (ERROR|WARN) ') GROUP BY container_name ORDER BY n DESC",
        query_intent="aggregation",
        flags=["FULL_SCAN", "INDEX_MISS"],
        result_preview=result_preview,
    )
    return RunTrace(
        run_id=run_id,
        experiment_name=experiment_name,
        incident_id=incident_id,
        engine="clickhouse_mcp",
        schema_variant="agent_native",
        prompt_variant="neutral",
        model="gpt-6.2-sol",
        seed=0,
        alert_time_utc="2026-01-05 16:57:04",
        started_at_utc="2026-01-05T16:58:00Z",
        total_wall_ms=2500.0,
        total_llm_ms=2467.0,
        total_db_ms=33.0,
        final_response=final_response,
        ground_truth_service="ts-route-service",
        ground_truth_fault="mem",
        mentioned_ground_truth_service=True,
        turns=[
            TurnRecord(1, 1467.0, 33.0, False, "", 10_000, 6_000, 500, 40, [query]),
            TurnRecord(2, 1000.0, 0.0, False, final_response, 11_000, 10_000, 300, 0, []),
        ],
    )


def test_format_sql_preserves_strings_and_breaks_clauses() -> None:
    sql = (
        "SELECT container_name, count() n, groupUniqArray(5)(substring(message,1,400)) examples "
        "FROM observability.logs "
        "WHERE timestamp >= '2026-01-05 16:54:00' AND timestamp < '2026-01-05 17:03:00' "
        "AND (match(message, ' (ERROR|WARN) FROM SELECT ') OR match(message, '^Exception:')) "
        "GROUP BY container_name ORDER BY n DESC LIMIT 20"
    )
    formatted = format_sql(sql)
    assert "' (ERROR|WARN) FROM SELECT '" in formatted
    assert "\nFROM observability.logs\n" in formatted
    assert "\nWHERE timestamp >= '2026-01-05 16:54:00' AND timestamp < '2026-01-05 17:03:00'\n" in formatted
    assert "\nGROUP BY container_name\n" in formatted
    assert "\nORDER BY n DESC\n" in formatted
    assert "\nLIMIT 20" in formatted


def test_describe_query_generates_readable_captions() -> None:
    q_mcp = _sample_query(
        "MCP: list_tables(database='observability', include_detailed_columns=False)",
        target_table="system",
        query_intent="schema_probe",
    )
    assert describe_query(q_mcp) == "list_tables(database='observability')"

    q_prim = _sample_query(
        "SELECT service_name FROM observability.traces_1m",
        target_table="traces_1m",
        query_intent="aggregation",
        flags=["PRIMITIVE:diff_latency_ratio"],
    )
    assert describe_query(q_prim) == "Run diff_latency_ratio MCP tool on 1m trace rollups"

    q_trace = _sample_query(
        "SELECT * FROM observability.traces WHERE trace_id IN ('1dd53f521325f3bf8d469f2fe3d6b653', 'fc879d40cff3302adfef137ebad669de')",
        target_table="traces",
        query_intent="trace_lookup",
    )
    assert describe_query(q_trace) == "Fetch spans for 2 traces"

    q_slow_spans = _sample_query(
        "SELECT timestamp, trace_id, service_name, duration_ms FROM observability.traces "
        "WHERE service_name IN ('ts-route-service', 'ts-travel2-service') ORDER BY duration_ms DESC LIMIT 35",
        target_table="traces",
        query_intent="trace_lookup",
    )
    assert describe_query(q_slow_spans) == "Find slowest spans across ts-route-service, ts-travel2-service"

    q_err = _sample_query(
        "SELECT container_name, count() FROM observability.logs WHERE match(message, ' (ERROR|WARN) ') GROUP BY container_name",
        target_table="logs",
        query_intent="aggregation",
    )
    assert "ERROR/WARN" in describe_query(q_err)
    assert "container" in describe_query(q_err)


def test_estimate_run_cost_usd() -> None:
    trace = _sample_trace()
    # uncached = 4000 + 1000 = 5000 ($0.010), cached = 16000 ($0.0016), output = 800 ($0.008) -> $0.0196
    assert estimate_run_cost_usd(trace) == 0.0196


def test_export_parquet_and_html_viewer_escapes_script_tags(tmp_path: Path) -> None:
    malicious_preview = "</script><script>alert('xss')</script>"
    trace = _sample_trace(result_preview=malicious_preview)

    parquet_path = export_traces_parquet([trace], tmp_path / "traces.parquet")
    rows = duckdb.sql(f"SELECT run_id, query_intent, flags, strict_passed FROM '{parquet_path}'").fetchall()
    assert rows == [("inc_048_s0", "aggregation", "FULL_SCAN,INDEX_MISS", True)]

    html_path = build_html_report([trace], tmp_path / "report.html")
    html = html_path.read_text(encoding="utf-8")
    assert "agent-db-lab" in html
    assert "</script><script>alert" not in html
    assert "<\\/script>" in html


def test_build_static_site_writes_manifest_runs_and_parquet(tmp_path: Path) -> None:
    exp1 = tmp_path / "results" / "experiment_baseline_512mb"
    exp2 = tmp_path / "results" / "experiment_primitives_512mb"
    exp1.mkdir(parents=True)
    exp2.mkdir(parents=True)

    t1 = _sample_trace(
        run_id="inc_048_base_s0",
        experiment_name="experiment_baseline_512mb",
        final_response="Root-cause service: ts-travel2-service showed HTTP 500 errors.",
    )
    t2 = _sample_trace(run_id="inc_048_prim_s0", experiment_name="experiment_primitives_512mb")
    (exp1 / "run_inc_048_base_s0.json").write_text(json.dumps(t1.to_dict()), encoding="utf-8")
    (exp2 / "run_inc_048_prim_s0.json").write_text(json.dumps(t2.to_dict()), encoding="utf-8")

    site_dir = tmp_path / "docs"
    summary = build_static_site([exp1, exp2], site_dir, featured_run_id="inc_048_prim_s0")
    assert summary["experiments"] == 2
    assert summary["incidents"] == 1
    assert summary["runs"] == 2
    assert summary["featured_run_id"] == "inc_048_prim_s0"

    assert (site_dir / "index.html").exists()
    assert (site_dir / ".nojekyll").exists()
    manifest = json.loads((site_dir / "data" / "manifest.json").read_text(encoding="utf-8"))
    assert [e["key"] for e in manifest["experiments"]] == ["baseline", "primitives"]
    assert manifest["experiments"][0]["pass_at_1"] == 0.0
    assert manifest["experiments"][1]["pass_at_1"] == 1.0

    run_json = json.loads((site_dir / "data" / "runs" / "primitives" / "inc_048_prim_s0.json").read_text("utf-8"))
    assert run_json["grade"]["passed"] is True
    assert run_json["turns"][0]["queries"][0]["caption"]
    assert "\nFROM observability.logs\n" in run_json["turns"][0]["queries"][0]["formatted_sql"]

    parquet_rows = duckdb.sql(
        f"SELECT count(*) FROM '{site_dir / 'data' / 'parquet' / 'primitives.parquet'}'"
    ).fetchall()
    assert parquet_rows == [(1,)]
