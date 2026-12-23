"""Prompt builders and neutral tool definitions for observational agent runs.

Design rule: keep the ``neutral`` prompt completely free of database-specific
index coaching (such as ``hasToken`` hints) so baseline runs measure how agents
*naturally* query the database when shown standard DDL.
"""

from __future__ import annotations

from typing import Any

RUN_SQL_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "name": "run_sql",
    "description": "Execute a read-only SQL query against the observability database and return the results.",
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "The read-only SQL query to run.",
            }
        },
        "required": ["query"],
        "additionalProperties": False,
    },
    "strict": True,
}


def build_system_prompt(engine_name: str, schema_ddl: str, prompt_variant: str = "neutral") -> str:
    """Construct the system prompt for an SRE investigation run.

    Args:
        engine_name: Database engine name (e.g. ``'clickhouse'`` or ``'postgres'``).
        schema_ddl: Exact table DDL shown to the agent.
        prompt_variant: Either ``'neutral'`` (no index coaching) or ``'hinted'``
            (explicit index/pruning guidance for controlled A/B comparison).

    Returns:
        System prompt string.
    """
    if prompt_variant not in {"neutral", "hinted"}:
        raise ValueError(f"Unknown prompt_variant {prompt_variant!r}; expected 'neutral' or 'hinted'")

    base = (
        f"You are an SRE investigating a production microservice incident using a read-only {engine_name} database.\n"
        "You have access to a single tool, `run_sql`, to query the tables below.\n\n"
        "Database schema:\n"
        f"```sql\n{schema_ddl}\n```\n\n"
        "Investigate the telemetry to determine:\n"
        "1. Which microservice is the root cause of the incident.\n"
        "2. What failure occurred and the supporting log/trace evidence.\n\n"
        "When you have enough evidence, provide a concise final diagnosis naming the root-cause service and failure."
    )

    if prompt_variant == "hinted":
        hint_block = (
            "\n\nQuerying guidance:\n"
            "- Always include tight `timestamp` bounds matching the primary key / minmax index.\n"
            "- When searching log text on an indexed `text` column, prefer `hasToken(message, ...)` or "
            "`hasAnyTokens(message, ...)` over broad unanchored regexes.\n"
            "- Prefer aggregated summaries (`GROUP BY`) or tight `LIMIT` clauses before fetching raw log bodies."
        )
        return base + hint_block

    return base


def build_mcp_system_prompt(
    engine_name: str,
    server_instructions: str | None = None,
    prompt_variant: str = "neutral",
) -> str:
    """Construct the system prompt for a true MCP run where the agent discovers schemas via tools.

    Unlike ``build_system_prompt``, this does *not* pre-inject ``SHOW CREATE TABLE`` DDL,
    matching real-world ``mcp-clickhouse`` deployments where the agent calls
    ``list_databases`` / ``list_tables`` / ``run_query`` itself.
    """
    if prompt_variant not in {"neutral", "hinted"}:
        raise ValueError(f"Unknown prompt_variant {prompt_variant!r}; expected 'neutral' or 'hinted'")

    base = (
        f"You are an SRE investigating a production microservice incident using a read-only {engine_name} "
        "MCP server.\n"
        "Use the available MCP tools to discover the observability database schema and query the telemetry.\n\n"
        "Investigate the telemetry to determine:\n"
        "1. Which microservice is the root cause of the incident.\n"
        "2. What failure occurred and the supporting log/trace evidence.\n\n"
        "When you have enough evidence, provide a concise final diagnosis naming the root-cause service and failure."
    )
    if server_instructions and server_instructions.strip():
        base += f"\n\nMCP server instructions:\n{server_instructions.strip()}"

    if prompt_variant == "hinted":
        hint_block = (
            "\n\nQuerying guidance:\n"
            "- Always include tight `timestamp` bounds matching the primary key / minmax index.\n"
            "- When searching log text on an indexed `text` column, prefer `hasToken(message, ...)` or "
            "`hasAnyTokens(message, ...)` over broad unanchored regexes.\n"
            "- Prefer aggregated summaries (`GROUP BY`) or tight `LIMIT` clauses before fetching raw log bodies."
        )
        return base + hint_block

    return base


def build_incident_prompt(alert_time_utc: str) -> str:
    """Build the per-incident user prompt exposing only the bare alert timestamp."""
    return (
        f"An incident was detected around {alert_time_utc} UTC. "
        "Investigate the `logs` and `traces` tables to identify the root-cause service and what failed."
    )
