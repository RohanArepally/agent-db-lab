"""True ``mcp-clickhouse`` agent runner using the official ClickHouse MCP server over stdio.

Architecture:
1. Spawns the real ``mcp-clickhouse`` server process (``python -m mcp_clickhouse.main``)
   pointed at ClickHouse with a unique per-run read-only HTTP user (``CLICKHOUSE_USER``).
2. Fetches the live MCP tool schemas (``list_databases``, ``list_tables``, ``run_query``)
   and server instructions directly via the official Python ``mcp`` client SDK, passing
   them unmodified to the OpenAI Responses API (``/v1/responses``).
3. Executes parallel tool batches concurrently over the MCP session while measuring
   pure tool/DB wall time (no telemetry queries inside the hot loop).
4. After the agent finishes, flushes ``system.query_log`` once via ``admin_user``,
   scrapes every query executed by ``WHERE user = '<mcp_user>'``, matches each
   ``run_query`` call to its ClickHouse execution telemetry, and runs
   ``EXPLAIN indexes = 1`` for every ``SELECT`` / ``WITH`` statement.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
import uuid
from contextlib import ExitStack
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from agent_db_lab.agent.observability_primitives import (
    OBSERVABILITY_PRIMITIVE_NAMES,
    build_diff_latency_ratio_sql,
    build_diff_log_templates_sql,
    format_diff_latency_ratio_output,
    format_diff_log_templates_output,
    get_observability_primitive_schemas,
)
from agent_db_lab.agent.openai_loop import (
    DEFAULT_MODEL,
    DEFAULT_REASONING_EFFORT,
    _extract_assistant_text,
    _extract_token_usage,
    _extract_tool_calls,
)
from agent_db_lab.agent.prompts import build_incident_prompt, build_mcp_system_prompt
from agent_db_lab.analysis import annotate_run_trace
from agent_db_lab.db.clickhouse import ClickHouseAdapter, LoggedQueryEntry, format_rows_for_agent
from agent_db_lab.models import Incident, QueryRecord, RunTrace, TurnRecord

TRAILING_FORMAT_RE = re.compile(r"\s+FORMAT\s+[A-Za-z0-9_]+\s*$", re.IGNORECASE)
DEFAULT_MCP_MAX_RESULT_BYTES = 32_768
DEFAULT_MCP_QUERY_TIMEOUT_SEC = 30


def _utc_now_iso() -> str:
    """Return current UTC timestamp as compact ISO-8601 string."""
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_sql_for_match(sql: str) -> str:
    """Normalize SQL whitespace and strip trailing ``FORMAT <fmt>`` for ``system.query_log`` matching."""
    cleaned = sql.strip().rstrip(";").strip()
    cleaned = TRAILING_FORMAT_RE.sub("", cleaned).strip().rstrip(";").strip()
    return re.sub(r"\s+", " ", cleaned)


def _resolve_mcp_sql_tool_name(tools: list[Any]) -> str:
    """Return the active SQL query tool name registered by ``mcp-clickhouse``."""
    names = [str(getattr(tool, "name", "")) for tool in tools]
    for candidate in ("run_query", "run_select_query"):
        if candidate in names:
            return candidate
    raise RuntimeError(f"mcp-clickhouse did not register a known SQL query tool; got {names!r}")


def _mcp_tool_to_openai_schema(tool: Any) -> dict[str, Any]:
    """Convert one MCP ``Tool`` definition into an OpenAI Responses API function tool dict."""
    input_schema = getattr(tool, "inputSchema", None) or getattr(tool, "input_schema", None)
    if not isinstance(input_schema, dict):
        input_schema = {"type": "object", "properties": {}}
    return {
        "type": "function",
        "name": str(getattr(tool, "name", "")),
        "description": str(getattr(tool, "description", "") or ""),
        "parameters": input_schema,
        # Official mcp-clickhouse schemas include optional params and dict[str, Any],
        # which require strict=False in OpenAI Responses API.
        "strict": False,
    }


def _extract_mcp_result_text(call_result: Any) -> tuple[str, bool]:
    """Flatten an MCP ``CallToolResult`` content blocks into ``(text, is_error)``."""
    is_error = bool(getattr(call_result, "isError", False) or getattr(call_result, "is_error", False))
    blocks = list(getattr(call_result, "content", None) or [])
    parts: list[str] = []
    for block in blocks:
        text = getattr(block, "text", None)
        if text is not None:
            parts.append(str(text))
        else:
            parts.append(str(block))
    return "\n".join(parts), is_error


def _parse_mcp_query_output(
    raw_text: str,
    is_error: bool,
    *,
    max_preview_rows: int = 100,
    max_preview_chars: int = 4000,
) -> tuple[int, int, bool, str | None, str]:
    """Extract ``(rows_returned, rows_shown, truncated, error, preview)`` from ``run_query`` output."""
    if is_error:
        err = raw_text.strip()[:2000] or "MCP tool returned an error"
        return 0, 0, False, err, err

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError:
        preview = raw_text.strip()[:max_preview_chars]
        return 0, 0, False, None, preview

    if isinstance(payload, dict) and isinstance(payload.get("columns"), list) and isinstance(payload.get("rows"), list):
        columns = [str(col) for col in payload["columns"]]
        raw_rows = payload["rows"]
        truncated = bool(payload.get("truncated", False))
        row_dicts: list[dict[str, Any]] = [
            dict(zip(columns, row, strict=False)) for row in raw_rows if isinstance(row, list)
        ]
        preview, shown, _ = format_rows_for_agent(
            row_dicts,
            total_rows=len(row_dicts),
            max_rows=max_preview_rows,
            max_chars=max_preview_chars,
        )
        return len(row_dicts), shown, truncated, None, preview

    return 0, 0, False, None, raw_text.strip()[:max_preview_chars]


def _format_non_sql_tool_label(tool_name: str, args: dict[str, Any]) -> str:
    """Format an MCP metadata call (e.g. ``list_tables``) cleanly for the trace SQL column."""
    if not args:
        return f"MCP: {tool_name}()"
    arg_str = ", ".join(f"{k}={v!r}" for k, v in sorted(args.items()))
    return f"MCP: {tool_name}({arg_str})"


def match_logged_queries(
    records: list[QueryRecord],
    logged_entries: list[LoggedQueryEntry],
) -> list[tuple[QueryRecord, LoggedQueryEntry]]:
    """Match ``run_query`` ``QueryRecord`` objects to ``system.query_log`` rows in order.

    Only records representing actual SQL statements (not ``MCP: list_*`` metadata
    calls) are matched. Uses normalized SQL equality first, then a prefix fallback
    for minor formatting rewrites, consuming each logged entry at most once.
    """
    sql_records = [r for r in records if not r.sql.strip().upper().startswith("MCP:")]
    used_indices: set[int] = set()
    normalized_logs = [normalize_sql_for_match(entry.query) for entry in logged_entries]
    matched: list[tuple[QueryRecord, LoggedQueryEntry]] = []

    for record in sql_records:
        target = normalize_sql_for_match(record.sql)
        if not target:
            continue

        chosen_idx: int | None = None
        for idx, candidate in enumerate(normalized_logs):
            if idx in used_indices:
                continue
            if candidate == target:
                chosen_idx = idx
                break

        if chosen_idx is None:
            prefix = target[:80]
            for idx, candidate in enumerate(normalized_logs):
                if idx in used_indices:
                    continue
                if candidate.startswith(prefix) or target.startswith(candidate[:80]):
                    chosen_idx = idx
                    break

        if chosen_idx is not None:
            used_indices.add(chosen_idx)
            matched.append((record, logged_entries[chosen_idx]))

    return matched


class MCPClickHouseRunner:
    """Run an OpenAI agent directly against the official ``mcp-clickhouse`` stdio server.

    After the agent completes its investigation, scrapes ClickHouse ``system.query_log``
    filtered by the run's unique ``mcp_user`` and runs ``EXPLAIN indexes = 1`` via the
    admin ``ClickHouseAdapter`` outside the agent's latency timer.
    """

    def __init__(
        self,
        *,
        mcp_user: str,
        clickhouse_url: str = "http://127.0.0.1:8123",
        clickhouse_database: str | None = "observability",
        mcp_password: str = "",
        model: str = DEFAULT_MODEL,
        reasoning_effort: str = DEFAULT_REASONING_EFFORT,
        max_turns: int = 20,
        max_result_bytes: int = DEFAULT_MCP_MAX_RESULT_BYTES,
        query_timeout_sec: int = DEFAULT_MCP_QUERY_TIMEOUT_SEC,
        enable_observability_primitives: bool = False,
        client: Any | None = None,
    ) -> None:
        self.mcp_user = mcp_user
        self.clickhouse_url = clickhouse_url
        self.clickhouse_database = clickhouse_database
        self.mcp_password = mcp_password
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.max_turns = max_turns
        self.max_result_bytes = max_result_bytes
        self.query_timeout_sec = query_timeout_sec
        self.enable_observability_primitives = enable_observability_primitives
        self._client = client

    def _get_openai_client(self) -> Any:
        """Lazily construct the default OpenAI client when not injected for tests."""
        if self._client is None:
            from openai import OpenAI

            self._client = OpenAI(max_retries=8)
        return self._client

    def _build_mcp_env(self) -> dict[str, str]:
        """Construct environment variables for the child ``mcp-clickhouse`` stdio server."""
        parsed = urlparse(self.clickhouse_url)
        host = parsed.hostname or "127.0.0.1"
        secure = parsed.scheme == "https"
        port = parsed.port or (8443 if secure else 8123)

        env = dict(os.environ)
        env.update(
            {
                "CLICKHOUSE_HOST": host,
                "CLICKHOUSE_PORT": str(port),
                "CLICKHOUSE_USER": self.mcp_user,
                "CLICKHOUSE_PASSWORD": self.mcp_password,
                "CLICKHOUSE_SECURE": "true" if secure else "false",
                "CLICKHOUSE_VERIFY": "false",
                "CLICKHOUSE_ENABLED": "true",
                "CHDB_ENABLED": "false",
                "CLICKHOUSE_ALLOW_WRITE_ACCESS": "false",
                "CLICKHOUSE_MCP_SERVER_TRANSPORT": "stdio",
                "CLICKHOUSE_MCP_MAX_RESULT_BYTES": str(self.max_result_bytes),
                "CLICKHOUSE_MCP_QUERY_TIMEOUT": str(self.query_timeout_sec),
            }
        )
        if self.clickhouse_database:
            env["CLICKHOUSE_DATABASE"] = self.clickhouse_database
        else:
            env.pop("CLICKHOUSE_DATABASE", None)
        return env

    async def _execute_mcp_batch(
        self,
        *,
        session: Any,
        tool_calls: list[Any],
        run_id: str,
        turn_idx: int,
        sql_tool_name: str = "run_query",
    ) -> tuple[list[QueryRecord], list[dict[str, Any]], float]:
        """Invoke one turn's MCP tool calls concurrently and record pure execution wall time."""
        batch_size = len(tool_calls)
        batch_start = time.perf_counter()

        async def _call_one(call_idx: int, tool_call: Any) -> tuple[QueryRecord, dict[str, Any]]:
            record_id = f"{run_id}_t{turn_idx:02d}_c{call_idx:02d}"
            started_utc = _utc_now_iso()
            fn_name = str(getattr(tool_call, "name", ""))
            raw_args = str(getattr(tool_call, "arguments", "") or "{}")
            call_id = str(getattr(tool_call, "call_id", ""))

            try:
                parsed_args = json.loads(raw_args)
                if not isinstance(parsed_args, dict):
                    raise ValueError("Tool arguments must be a JSON object.")
            except (json.JSONDecodeError, ValueError) as exc:
                err_text = f"Invalid JSON tool arguments: {exc}"
                record = QueryRecord(
                    query_id=record_id,
                    turn_idx=turn_idx,
                    call_idx_in_turn=call_idx,
                    batch_size=batch_size,
                    sql=raw_args,
                    started_at_utc=started_utc,
                    db_wall_ms=0.0,
                    rows_returned=0,
                    rows_shown=0,
                    truncated=False,
                    error=err_text,
                    result_preview=err_text,
                )
                return record, {"type": "function_call_output", "call_id": call_id, "output": err_text}

            call_start = time.perf_counter()
            primitive_meta: dict[str, Any] | None = None
            primitive_sql: str | None = None
            try:
                if fn_name in OBSERVABILITY_PRIMITIVE_NAMES and self.enable_observability_primitives:
                    if fn_name == "diff_latency_ratio":
                        primitive_sql, primitive_meta = build_diff_latency_ratio_sql(parsed_args)
                    else:
                        primitive_sql, primitive_meta = build_diff_log_templates_sql(parsed_args)
                    # Execute via official mcp-clickhouse SQL tool under identical mcp_user & governors
                    call_result = await session.call_tool(sql_tool_name, {"query": primitive_sql})
                else:
                    call_result = await session.call_tool(fn_name, parsed_args)
                call_wall_ms = (time.perf_counter() - call_start) * 1000.0
                raw_output, is_error = _extract_mcp_result_text(call_result)
            except Exception as exc:  # noqa: BLE001
                call_wall_ms = (time.perf_counter() - call_start) * 1000.0
                raw_output = f"MCP call error ({fn_name}): {exc}"
                is_error = True

            model_output = raw_output
            extra_flags: list[str] = []
            if primitive_sql is not None and primitive_meta is not None:
                sql_text = primitive_sql
                extra_flags.append(f"PRIMITIVE:{fn_name}")
                rows_ret, rows_shown, truncated, err_msg, _ = _parse_mcp_query_output(
                    raw_output,
                    is_error,
                )
                if not is_error:
                    if fn_name == "diff_latency_ratio":
                        model_output = format_diff_latency_ratio_output(raw_output, primitive_meta)
                    else:
                        model_output = format_diff_log_templates_output(raw_output, primitive_meta)
                preview = model_output[:4000]
            elif fn_name in {"run_query", "run_select_query"}:
                sql_text = str(parsed_args.get("query", raw_args))
                rows_ret, rows_shown, truncated, err_msg, preview = _parse_mcp_query_output(
                    raw_output,
                    is_error,
                )
            else:
                sql_text = _format_non_sql_tool_label(fn_name, parsed_args)
                rows_ret = 0
                rows_shown = 0
                truncated = False
                err_msg = raw_output[:2000] if is_error else None
                preview = raw_output[:4000]

            record = QueryRecord(
                query_id=record_id,
                turn_idx=turn_idx,
                call_idx_in_turn=call_idx,
                batch_size=batch_size,
                sql=sql_text,
                started_at_utc=started_utc,
                db_wall_ms=call_wall_ms,
                rows_returned=rows_ret,
                rows_shown=rows_shown,
                truncated=truncated,
                error=err_msg,
                result_preview=preview,
                flags=extra_flags,
            )
            tool_output = {
                "type": "function_call_output",
                "call_id": call_id,
                "output": model_output,
            }
            return record, tool_output

        results = await asyncio.gather(*(_call_one(idx, tc) for idx, tc in enumerate(tool_calls)))
        batch_wall_ms = (time.perf_counter() - batch_start) * 1000.0
        records = [item[0] for item in results]
        tool_outputs = [item[1] for item in results]
        return records, tool_outputs, batch_wall_ms

    async def _run_async(
        self,
        *,
        incident: Incident,
        db: ClickHouseAdapter,
        experiment_name: str,
        schema_variant: str,
        prompt_variant: str,
        seed: int,
    ) -> RunTrace:
        """Async implementation driving the live ``mcp-clickhouse`` stdio session."""
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        client = self._get_openai_client()
        run_id = f"{incident.incident_id}_{schema_variant}_{prompt_variant}_mcp_s{seed}_{uuid.uuid4().hex[:6]}"
        started_at_utc = _utc_now_iso()
        table_stats = db.table_stats()

        server_params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "mcp_clickhouse.main"],
            env=self._build_mcp_env(),
        )

        turns: list[TurnRecord] = []
        final_response = ""

        with ExitStack() as stack:
            devnull = stack.enter_context(open(os.devnull, "w", encoding="utf-8"))
            async with (
                stdio_client(server_params, errlog=devnull) as (read_stream, write_stream),
                ClientSession(read_stream, write_stream) as session,
            ):
                init_result = await session.initialize()
                server_instructions = getattr(init_result, "instructions", None)
                listed = await session.list_tools()
                sql_tool_name = _resolve_mcp_sql_tool_name(listed.tools)
                openai_tools = [_mcp_tool_to_openai_schema(tool) for tool in listed.tools]
                if self.enable_observability_primitives:
                    openai_tools.extend(get_observability_primitive_schemas())

                system_prompt = build_mcp_system_prompt(
                    engine_name=db.engine_name,
                    server_instructions=str(server_instructions) if server_instructions else None,
                    prompt_variant=prompt_variant,
                )
                next_input: str | list[dict[str, Any]] = build_incident_prompt(incident.alert_time_utc)
                previous_response_id: str | None = None

                run_start = time.perf_counter()
                for turn_idx in range(1, self.max_turns + 1):
                    request_kwargs: dict[str, Any] = {
                        "model": self.model,
                        "instructions": system_prompt,
                        "input": next_input,
                        "tools": openai_tools,
                        "parallel_tool_calls": True,
                    }
                    if previous_response_id is not None:
                        request_kwargs["previous_response_id"] = previous_response_id
                    if self.reasoning_effort and self.reasoning_effort != "none":
                        request_kwargs["reasoning"] = {"effort": self.reasoning_effort, "summary": "auto"}

                    llm_start = time.perf_counter()
                    response = await asyncio.to_thread(client.responses.create, **request_kwargs)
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

                    query_records, tool_outputs, db_batch_wall_ms = await self._execute_mcp_batch(
                        session=session,
                        tool_calls=tool_calls,
                        run_id=run_id,
                        turn_idx=turn_idx,
                        sql_tool_name=sql_tool_name,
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

        # Post-run telemetry scrape via admin_user (strictly outside total_wall_ms & db_batch_wall_ms)
        all_records = [q for turn in turns for q in turn.queries]
        logged_entries = db.scrape_user_query_log(self.mcp_user)
        for record, entry in match_logged_queries(all_records, logged_entries):
            record.query_id = entry.query_id or record.query_id
            record.telemetry = entry.telemetry
            if entry.telemetry.result_rows > record.rows_returned:
                record.rows_returned = entry.telemetry.result_rows
            record.telemetry.explain = db.explain_query(record.sql)

        total_llm_ms = sum(t.llm_wall_ms for t in turns)
        total_db_ms = sum(t.db_batch_wall_ms for t in turns)
        mentioned = incident.ground_truth_service.lower() in final_response.lower()

        trace = RunTrace(
            run_id=run_id,
            experiment_name=experiment_name,
            incident_id=incident.incident_id,
            engine="clickhouse_mcp",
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

    def run(
        self,
        *,
        incident: Incident,
        db: ClickHouseAdapter,
        experiment_name: str,
        schema_variant: str,
        prompt_variant: str = "neutral",
        seed: int = 0,
    ) -> RunTrace:
        """Execute one complete SRE investigation via live ``mcp-clickhouse`` and return ``RunTrace``."""
        return asyncio.run(
            self._run_async(
                incident=incident,
                db=db,
                experiment_name=experiment_name,
                schema_variant=schema_variant,
                prompt_variant=prompt_variant,
                seed=seed,
            )
        )
