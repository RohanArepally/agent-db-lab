"""Unit tests for the minimal OpenAI tool loop (parallel calls, token accounting, zero leakage)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from agent_db_lab.agent.openai_loop import OpenAIToolLoopRunner
from agent_db_lab.db.base import QueryExecutionResult
from agent_db_lab.models import ExplainIndexSummary, Incident, QueryTelemetry, TableStats


class FakeDatabaseAdapter:
    """In-memory deterministic database adapter for testing the agent loop offline."""

    def __init__(self) -> None:
        self.executed_queries: list[tuple[str, str]] = []

    @property
    def engine_name(self) -> str:
        return "clickhouse"

    def schema_ddl(self) -> str:
        return "CREATE TABLE logs (timestamp DateTime('UTC'), container_name String, message String) ENGINE = MergeTree ORDER BY timestamp"

    def table_stats(self) -> dict[str, TableStats]:
        return {
            "logs": TableStats("bench_raw", "logs", 100_000, 5_000_000, 20_000_000, 100),
        }

    def execute_query(
        self,
        sql: str,
        query_id: str,
        max_rows: int = 100,
        max_chars: int = 16_000,
    ) -> QueryExecutionResult:
        self.executed_queries.append((query_id, sql))
        return QueryExecutionResult(
            query_id=query_id,
            sql=sql,
            db_wall_ms=12.5,
            rows_returned=1,
            rows_shown=1,
            truncated=False,
            formatted_output="container_name | cnt\n---\nts-order-service | 42\n\n(1 rows)",
            raw_rows=[{"container_name": "ts-order-service", "cnt": 42}],
            error=None,
        )

    def fetch_telemetry(self, query_id: str, sql: str) -> QueryTelemetry:
        return QueryTelemetry(
            query_duration_ms=11.0,
            read_rows=10_000,
            read_bytes=2_000_000,
            result_rows=1,
            memory_usage_bytes=512_000,
            explain=ExplainIndexSummary(
                raw_explain="PrimaryKey\nGranules: 10/100",
                primary_key_used=True,
                secondary_indexes_used=[],
                selected_granules=10,
                total_granules=100,
            ),
        )


class FakeOpenAIClient:
    """Scripted OpenAI Responses API stub returning a parallel turn then a final diagnosis."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.responses = SimpleNamespace(create=self._create)

    def _create(self, **kwargs: Any) -> Any:
        snapshot = dict(kwargs)
        self.calls.append(snapshot)
        if len(self.calls) == 1:
            tc1 = SimpleNamespace(
                type="function_call",
                call_id="call_1",
                name="run_sql",
                arguments=json.dumps({"query": "SELECT container_name, count() FROM logs GROUP BY 1"}),
            )
            tc2 = SimpleNamespace(
                type="function_call",
                call_id="call_2",
                name="run_sql",
                arguments=json.dumps({"query": "SELECT service_name, count() FROM traces GROUP BY 1"}),
            )
            reasoning_item = SimpleNamespace(
                type="reasoning",
                summary=[SimpleNamespace(text="Plan: inspect error distribution across logs and traces.")],
            )
            usage = SimpleNamespace(
                input_tokens=500,
                output_tokens=60,
                input_tokens_details=SimpleNamespace(cached_tokens=0),
            )
            return SimpleNamespace(
                id="resp_1",
                output_text="",
                output=[reasoning_item, tc1, tc2],
                usage=usage,
            )

        usage = SimpleNamespace(
            input_tokens=900,
            output_tokens=40,
            input_tokens_details=SimpleNamespace(cached_tokens=450),
        )
        return SimpleNamespace(
            id="resp_2",
            output_text="Root cause is ts-order-service experiencing high error counts.",
            output=[],
            usage=usage,
        )


def test_openai_tool_loop_handles_parallel_turn_and_zero_leakage() -> None:
    incident = Incident(
        incident_id="inc_001",
        suite="re3tt",
        source_case="re3tt_ts-order-service_f1_1",
        ground_truth_service="ts-order-service",
        ground_truth_fault="f1",
        alert_time_utc="2026-01-01 00:12:00",
        inject_time_epoch=1767226200,
        window_start_epoch=1767225600,
        window_end_epoch=1767226800,
        observable_in_logs_traces=True,
    )
    fake_db = FakeDatabaseAdapter()
    fake_client = FakeOpenAIClient()

    runner = OpenAIToolLoopRunner(model="gpt-6.2-sol", reasoning_effort="medium", max_turns=5, client=fake_client)
    trace = runner.run(
        incident=incident,
        db=fake_db,
        experiment_name="unit_test",
        schema_variant="raw",
        prompt_variant="neutral",
        seed=0,
    )

    # Confirm zero leakage in initial prompts sent to the LLM via Responses API
    first_call = fake_client.calls[0]
    prompt_blob = json.dumps({"instructions": first_call["instructions"], "input": first_call["input"]})
    assert "re3tt_ts-order-service_f1_1" not in prompt_blob
    assert "ts-order-service" not in prompt_blob
    assert "hasToken" not in prompt_blob
    assert first_call["parallel_tool_calls"] is True
    assert first_call["reasoning"] == {"effort": "medium", "summary": "auto"}
    assert "Plan: inspect error distribution" in trace.turns[0].assistant_text

    # Confirm previous_response_id chaining and function_call_output format on Turn 2
    second_call = fake_client.calls[1]
    assert second_call["previous_response_id"] == "resp_1"
    assert [item["type"] for item in second_call["input"]] == ["function_call_output", "function_call_output"]
    assert [item["call_id"] for item in second_call["input"]] == ["call_1", "call_2"]

    # Confirm parallel batch and telemetry capture
    assert len(trace.turns) == 2
    assert trace.turns[0].is_parallel is True
    assert len(trace.turns[0].queries) == 2
    assert all("PARALLEL" in q.flags for q in trace.turns[0].queries)
    assert trace.turns[1].cached_input_tokens == 450
    assert trace.mentioned_ground_truth_service is True
