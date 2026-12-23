"""Unit tests for true mcp-clickhouse runner helpers and system.query_log matching."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from agent_db_lab.agent.mcp_clickhouse_loop import (
    MCPClickHouseRunner,
    _mcp_tool_to_openai_schema,
    _parse_mcp_query_output,
    _resolve_mcp_sql_tool_name,
    match_logged_queries,
    normalize_sql_for_match,
)
from agent_db_lab.db.clickhouse import LoggedQueryEntry
from agent_db_lab.modal_runner import _build_mcp_user_xml
from agent_db_lab.models import QueryRecord, QueryTelemetry


def test_normalize_sql_and_match_logged_queries() -> None:
    assert normalize_sql_for_match("SELECT  count()  FROM logs;\nFORMAT Native") == "SELECT count() FROM logs"

    r_meta = QueryRecord(
        query_id="local_0",
        turn_idx=1,
        call_idx_in_turn=0,
        batch_size=1,
        sql="MCP: list_tables(database='observability')",
        started_at_utc="2026-01-01T00:00:00Z",
        db_wall_ms=10.0,
        rows_returned=0,
        rows_shown=0,
        truncated=False,
    )
    r_q1 = QueryRecord(
        query_id="local_1",
        turn_idx=2,
        call_idx_in_turn=0,
        batch_size=2,
        sql="SELECT count()\nFROM logs;",
        started_at_utc="2026-01-01T00:00:01Z",
        db_wall_ms=25.0,
        rows_returned=1,
        rows_shown=1,
        truncated=False,
    )
    r_q2 = QueryRecord(
        query_id="local_2",
        turn_idx=2,
        call_idx_in_turn=1,
        batch_size=2,
        sql="SELECT count() FROM logs",
        started_at_utc="2026-01-01T00:00:01Z",
        db_wall_ms=30.0,
        rows_returned=1,
        rows_shown=1,
        truncated=False,
    )

    logged = [
        LoggedQueryEntry(
            query_id="ch_meta_1",
            query="SELECT name FROM system.tables WHERE database = 'observability' FORMAT Native",
            event_time_microseconds="2026-01-01 00:00:00.100000",
            telemetry=QueryTelemetry(query_duration_ms=2.0, read_rows=2),
        ),
        LoggedQueryEntry(
            query_id="ch_q_1",
            query="SELECT count() FROM logs FORMAT Native",
            event_time_microseconds="2026-01-01 00:00:01.100000",
            telemetry=QueryTelemetry(query_duration_ms=20.0, read_rows=100, read_bytes=1024),
        ),
        LoggedQueryEntry(
            query_id="ch_q_2",
            query="SELECT count() FROM logs FORMAT Native",
            event_time_microseconds="2026-01-01 00:00:01.200000",
            telemetry=QueryTelemetry(query_duration_ms=24.0, read_rows=100, read_bytes=2048),
        ),
    ]

    pairs = match_logged_queries([r_meta, r_q1, r_q2], logged)
    assert len(pairs) == 2
    assert pairs[0][0] is r_q1 and pairs[0][1].query_id == "ch_q_1"
    assert pairs[1][0] is r_q2 and pairs[1][1].query_id == "ch_q_2"


def test_parse_mcp_query_output_and_tool_schema_conversion() -> None:
    payload = json.dumps(
        {
            "columns": ["timestamp", "container_name", "message"],
            "rows": [
                ["2026-01-01 12:00:00", "ts-auth-service", "ERROR login failed"],
                ["2026-01-01 12:00:01", "ts-auth-service", "ERROR login failed"],
            ],
            "truncated": True,
            "max_result_bytes": 32768,
        }
    )
    rows_ret, rows_shown, truncated, err, preview = _parse_mcp_query_output(payload, is_error=False)
    assert rows_ret == 2
    assert rows_shown == 2
    assert truncated is True
    assert err is None
    assert "ts-auth-service" in preview

    _, _, _, err_msg, _ = _parse_mcp_query_output("Code: 60. Unknown table", is_error=True)
    assert err_msg == "Code: 60. Unknown table"

    fake_tool = SimpleNamespace(
        name="run_query",
        description="Execute SQL queries in ClickHouse.",
        inputSchema={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    )
    oa = _mcp_tool_to_openai_schema(fake_tool)
    assert oa["type"] == "function"
    assert oa["name"] == "run_query"
    assert oa["strict"] is False

    xml = _build_mcp_user_xml("mcp_inc_018_indexed_abc123")
    assert "<readonly>2</readonly>" in xml
    assert "<mcp_inc_018_indexed_abc123>" in xml


def test_resolve_sql_tool_name_and_primitive_routing() -> None:
    tools_v010 = [SimpleNamespace(name="list_databases"), SimpleNamespace(name="run_query")]
    assert _resolve_mcp_sql_tool_name(tools_v010) == "run_query"

    tools_legacy = [SimpleNamespace(name="list_tables"), SimpleNamespace(name="run_select_query")]
    assert _resolve_mcp_sql_tool_name(tools_legacy) == "run_select_query"

    with pytest.raises(RuntimeError, match="known SQL query tool"):
        _resolve_mcp_sql_tool_name([SimpleNamespace(name="list_databases")])

    recorded_calls: list[tuple[str, dict[str, object]]] = []

    class FakeSession:
        async def call_tool(self, name: str, args: dict[str, object]) -> SimpleNamespace:
            recorded_calls.append((name, args))
            if name != "run_query":
                return SimpleNamespace(
                    isError=True,
                    content=[SimpleNamespace(text=f"Unknown tool: {name!r}")],
                )
            payload = json.dumps(
                {
                    "columns": [
                        "service_name",
                        "method_name",
                        "spans_pre",
                        "spans_post",
                        "errs_pre",
                        "errs_post",
                        "p50_pre",
                        "p50_post",
                        "p95_pre",
                        "p95_post",
                        "peak_p95_post",
                        "max_post",
                        "p95_ratio",
                        "p95_delta_ms",
                        "vol_ratio",
                    ],
                    "rows": [
                        ["ts-train-service", "find", 100, 50, 0, 0, 1.0, 20.0, 2.0, 40.0, 50.0, 60.0, 20.0, 38.0, 1.0],
                    ],
                }
            )
            return SimpleNamespace(isError=False, content=[SimpleNamespace(text=payload)])

    runner = MCPClickHouseRunner(mcp_user="mcp_test", enable_observability_primitives=True)
    tc = SimpleNamespace(
        name="diff_latency_ratio",
        arguments=json.dumps({"alert_time_utc": "2026-01-06 21:45:02"}),
        call_id="call_1",
    )
    records, outputs, _ = asyncio.run(
        runner._execute_mcp_batch(
            session=FakeSession(),
            tool_calls=[tc],
            run_id="r1",
            turn_idx=1,
            sql_tool_name="run_query",
        )
    )
    assert len(recorded_calls) == 1
    assert recorded_calls[0][0] == "run_query"
    assert "observability.traces_1m" in str(recorded_calls[0][1]["query"])
    assert records[0].error is None
    assert "PRIMITIVE:diff_latency_ratio" in records[0].flags
    assert "20.0x" in str(outputs[0]["output"])
