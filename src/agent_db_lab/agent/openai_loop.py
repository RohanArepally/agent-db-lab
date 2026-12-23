"""Minimal pure-Python OpenAI Responses API tool loop for observing database query patterns.

Uses ``/v1/responses`` (required for native tool calling on reasoning models such
as ``gpt-6.2-sol``, and supported across modern OpenAI models) with
``previous_response_id`` chaining so reasoning context and prompt caches stay
intact across turns.
"""

from __future__ import annotations

import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

from agent_db_lab.agent.prompts import RUN_SQL_TOOL_SCHEMA, build_incident_prompt, build_system_prompt
from agent_db_lab.analysis import annotate_run_trace
from agent_db_lab.db.base import DatabaseAdapter, QueryExecutionResult
from agent_db_lab.models import Incident, QueryRecord, RunTrace, TurnRecord

DEFAULT_MODEL = "gpt-6.2-sol"
DEFAULT_REASONING_EFFORT = "medium"


def _utc_now_iso() -> str:
    """Return current UTC timestamp as compact ISO-8601 string."""
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_token_usage(response: Any) -> tuple[int, int, int]:
    """Extract ``(input_tokens, cached_input_tokens, output_tokens)`` from a Responses API payload."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return 0, 0, 0
    input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
    details = getattr(usage, "input_tokens_details", None)
    cached_tokens = int(getattr(details, "cached_tokens", 0) or 0) if details is not None else 0
    return input_tokens, cached_tokens, output_tokens


def _extract_tool_calls(response: Any) -> list[Any]:
    """Return all ``function_call`` output items emitted by one Responses API turn."""
    output_items = list(getattr(response, "output", None) or [])
    return [item for item in output_items if getattr(item, "type", None) == "function_call"]


def _extract_assistant_text(response: Any) -> str:
    """Combine visible assistant text and reasoning summary text (for reasoning models like gpt-6.2-sol)."""
    parts: list[str] = []
    for item in getattr(response, "output", None) or []:
        if getattr(item, "type", None) == "reasoning":
            summaries = [str(getattr(seg, "text", "") or "").strip() for seg in (getattr(item, "summary", None) or [])]
            summary_text = "\n".join(s for s in summaries if s)
            if summary_text:
                parts.append(f"[reasoning summary]\n{summary_text}")
    visible = str(getattr(response, "output_text", "") or "").strip()
    if visible:
        parts.append(visible)
    return "\n\n".join(parts)


def _parse_sql_argument(raw_arguments: str) -> tuple[str | None, str | None]:
    """Parse the ``query`` field from a tool call's JSON argument string."""
    try:
        parsed = json.loads(raw_arguments)
    except json.JSONDecodeError as exc:
        return None, f"Invalid JSON tool arguments: {exc}"
    if not isinstance(parsed, dict) or not isinstance(parsed.get("query"), str):
        return None, "Tool arguments must be a JSON object with string field 'query'."
    return parsed["query"], None


class OpenAIToolLoopRunner:
    """Minimal OpenAI Responses API tool loop with parallel tool-call support.

    Attributes:
        model: OpenAI model identifier (default ``'gpt-6.2-sol'``).
        reasoning_effort: Reasoning effort passed to ``reasoning={"effort": ...}``
            (or ``'none'`` to omit the ``reasoning`` field).
        max_turns: Hard cap on assistant turns per investigation.
        max_rows_per_query: Maximum rows formatted back into context per SQL call.
        max_chars_per_query: Maximum characters formatted back into context per SQL call.
    """

    def __init__(
        self,
        *,
        model: str = DEFAULT_MODEL,
        reasoning_effort: str = DEFAULT_REASONING_EFFORT,
        max_turns: int = 20,
        max_rows_per_query: int = 100,
        max_chars_per_query: int = 16_000,
        client: Any | None = None,
    ) -> None:
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.max_turns = max_turns
        self.max_rows_per_query = max_rows_per_query
        self.max_chars_per_query = max_chars_per_query
        self._client = client

    def _get_client(self) -> Any:
        """Lazily construct the default OpenAI client when not injected for tests."""
        if self._client is None:
            from openai import OpenAI

            self._client = OpenAI(max_retries=8)
        return self._client

    def _execute_tool_batch(
        self,
        *,
        tool_calls: list[Any],
        run_id: str,
        turn_idx: int,
        db: DatabaseAdapter,
    ) -> tuple[list[QueryRecord], list[dict[str, Any]], float]:
        """Run one assistant turn's tool calls (synchronously if 1, concurrently if >1)."""
        batch_size = len(tool_calls)
        batch_start = time.perf_counter()

        def _run_one(call_idx: int, tool_call: Any) -> tuple[QueryRecord, dict[str, Any]]:
            query_id = f"{run_id}_t{turn_idx:02d}_c{call_idx:02d}"
            started_utc = _utc_now_iso()
            fn_name = str(getattr(tool_call, "name", ""))
            raw_args = str(getattr(tool_call, "arguments", ""))
            call_id = str(getattr(tool_call, "call_id", ""))
            sql, arg_error = _parse_sql_argument(raw_args)

            if fn_name != "run_sql" or arg_error is not None or sql is None:
                err_text = arg_error or f"Unknown tool: {fn_name}"
                record = QueryRecord(
                    query_id=query_id,
                    turn_idx=turn_idx,
                    call_idx_in_turn=call_idx,
                    batch_size=batch_size,
                    sql=sql or raw_args,
                    started_at_utc=started_utc,
                    db_wall_ms=0.0,
                    rows_returned=0,
                    rows_shown=0,
                    truncated=False,
                    error=err_text,
                    result_preview=err_text,
                )
                return record, {"type": "function_call_output", "call_id": call_id, "output": err_text}

            exec_result: QueryExecutionResult = db.execute_query(
                sql=sql,
                query_id=query_id,
                max_rows=self.max_rows_per_query,
                max_chars=self.max_chars_per_query,
            )
            record = QueryRecord(
                query_id=query_id,
                turn_idx=turn_idx,
                call_idx_in_turn=call_idx,
                batch_size=batch_size,
                sql=sql,
                started_at_utc=started_utc,
                db_wall_ms=exec_result.db_wall_ms,
                rows_returned=exec_result.rows_returned,
                rows_shown=exec_result.rows_shown,
                truncated=exec_result.truncated,
                error=exec_result.error,
                result_preview=exec_result.formatted_output[:4000],
            )
            tool_output = {
                "type": "function_call_output",
                "call_id": call_id,
                "output": exec_result.formatted_output,
            }
            return record, tool_output

        if batch_size == 1:
            results = [_run_one(0, tool_calls[0])]
        else:
            with ThreadPoolExecutor(max_workers=min(batch_size, 8)) as pool:
                futures = [pool.submit(_run_one, idx, tc) for idx, tc in enumerate(tool_calls)]
                results = [fut.result() for fut in futures]

        batch_wall_ms = (time.perf_counter() - batch_start) * 1000.0
        records = [item[0] for item in results]
        tool_outputs = [item[1] for item in results]
        return records, tool_outputs, batch_wall_ms

    def run(
        self,
        *,
        incident: Incident,
        db: DatabaseAdapter,
        experiment_name: str,
        schema_variant: str,
        prompt_variant: str = "neutral",
        seed: int = 0,
    ) -> RunTrace:
        """Execute one complete SRE investigation and return an annotated ``RunTrace``."""
        client = self._get_client()
        run_id = f"{incident.incident_id}_{schema_variant}_{prompt_variant}_s{seed}_{uuid.uuid4().hex[:6]}"
        started_at_utc = _utc_now_iso()
        run_start = time.perf_counter()

        schema_ddl = db.schema_ddl()
        table_stats = db.table_stats()
        system_prompt = build_system_prompt(db.engine_name, schema_ddl, prompt_variant)

        next_input: str | list[dict[str, Any]] = build_incident_prompt(incident.alert_time_utc)
        previous_response_id: str | None = None
        turns: list[TurnRecord] = []
        final_response = ""

        for turn_idx in range(1, self.max_turns + 1):
            request_kwargs: dict[str, Any] = {
                "model": self.model,
                "instructions": system_prompt,
                "input": next_input,
                "tools": [RUN_SQL_TOOL_SCHEMA],
                "parallel_tool_calls": True,
            }
            if previous_response_id is not None:
                request_kwargs["previous_response_id"] = previous_response_id
            if self.reasoning_effort and self.reasoning_effort != "none":
                request_kwargs["reasoning"] = {"effort": self.reasoning_effort, "summary": "auto"}

            llm_start = time.perf_counter()
            response = client.responses.create(**request_kwargs)
            llm_wall_ms = (time.perf_counter() - llm_start) * 1000.0

            previous_response_id = str(getattr(response, "id", "") or "") or previous_response_id
            assistant_text = _extract_assistant_text(response)
            tool_calls = _extract_tool_calls(response)
            input_tokens, cached_tokens, output_tokens = _extract_token_usage(response)

            if not tool_calls:
                final_response = assistant_text
                turns.append(
                    TurnRecord(
                        turn_idx=turn_idx,
                        llm_wall_ms=llm_wall_ms,
                        db_batch_wall_ms=0.0,
                        is_parallel=False,
                        assistant_text=assistant_text,
                        input_tokens=input_tokens,
                        cached_input_tokens=cached_tokens,
                        output_tokens=output_tokens,
                        tool_result_chars=0,
                        queries=[],
                    )
                )
                break

            query_records, tool_outputs, db_batch_wall_ms = self._execute_tool_batch(
                tool_calls=tool_calls,
                run_id=run_id,
                turn_idx=turn_idx,
                db=db,
            )
            next_input = tool_outputs
            tool_chars = sum(len(str(item["output"])) for item in tool_outputs)

            turns.append(
                TurnRecord(
                    turn_idx=turn_idx,
                    llm_wall_ms=llm_wall_ms,
                    db_batch_wall_ms=db_batch_wall_ms,
                    is_parallel=len(tool_calls) > 1,
                    assistant_text=assistant_text,
                    input_tokens=input_tokens,
                    cached_input_tokens=cached_tokens,
                    output_tokens=output_tokens,
                    tool_result_chars=tool_chars,
                    queries=query_records,
                )
            )
        else:
            final_response = f"[max_turns={self.max_turns} reached without final diagnosis]"

        total_wall_ms = (time.perf_counter() - run_start) * 1000.0
        total_llm_ms = sum(t.llm_wall_ms for t in turns)
        total_db_ms = sum(t.db_batch_wall_ms for t in turns)
        mentioned = incident.ground_truth_service.lower() in final_response.lower()

        # Collect engine telemetry & EXPLAIN plans *after* the agent finishes so
        # SYSTEM FLUSH LOGS / EXPLAIN overhead never inflates db_batch_wall_ms.
        all_records = [q for turn in turns for q in turn.queries if q.db_wall_ms > 0.0 or q.error is None]
        if all_records:
            batch_fn = getattr(db, "fetch_telemetry_batch", None)
            if callable(batch_fn):
                tel_map = batch_fn([(q.query_id, q.sql) for q in all_records])
                for q in all_records:
                    if q.query_id in tel_map:
                        q.telemetry = tel_map[q.query_id]
            else:
                for q in all_records:
                    q.telemetry = db.fetch_telemetry(query_id=q.query_id, sql=q.sql)

        trace = RunTrace(
            run_id=run_id,
            experiment_name=experiment_name,
            incident_id=incident.incident_id,
            engine=db.engine_name,
            schema_variant=schema_variant,
            prompt_variant=prompt_variant,
            model=self.model,
            seed=seed,
            alert_time_utc=incident.alert_time_utc,
            started_at_utc=started_at_utc,
            total_wall_ms=total_wall_ms,
            total_llm_ms=total_llm_ms,
            total_db_ms=total_db_ms,
            final_response=final_response,
            ground_truth_service=incident.ground_truth_service,
            ground_truth_fault=incident.ground_truth_fault,
            mentioned_ground_truth_service=mentioned,
            table_stats=table_stats,
            turns=turns,
        )
        return annotate_run_trace(trace)
