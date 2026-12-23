"""Unit tests for Arm 2 generic observability MCP primitives."""

from __future__ import annotations

import json

import pytest

from agent_db_lab.agent.observability_primitives import (
    build_diff_latency_ratio_sql,
    build_diff_log_templates_sql,
    format_diff_latency_ratio_output,
    format_diff_log_templates_output,
    get_observability_primitive_schemas,
)


def test_schemas_are_valid_openai_tools() -> None:
    schemas = get_observability_primitive_schemas()
    names = {s["name"] for s in schemas}
    assert names == {"diff_latency_ratio", "diff_log_templates"}
    for schema in schemas:
        assert schema["type"] == "function"
        assert schema["strict"] is False
        assert "alert_time_utc" in schema["parameters"]["required"]


def test_build_diff_latency_ratio_sql_and_formatting() -> None:
    sql, meta = build_diff_latency_ratio_sql({"alert_time_utc": "2026-01-06 21:45:02"})
    assert "observability.traces_1m" in sql
    assert "2026-01-06 21:33:02" in sql
    assert "2026-01-06 21:43:02" in sql
    assert "2026-01-06 21:50:02" in sql

    fake_json = json.dumps(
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
                [
                    "ts-train-service",
                    "find ts.trainType",
                    1200,
                    600,
                    0,
                    0,
                    1.1,
                    15.0,
                    1.5,
                    31.9,
                    45.0,
                    90.0,
                    21.27,
                    30.4,
                    1.0,
                ],
                [
                    "ts-auth-service",
                    "POST /login",
                    800,
                    400,
                    0,
                    0,
                    300.0,
                    500.0,
                    634.0,
                    1204.0,
                    1300.0,
                    1400.0,
                    1.9,
                    570.0,
                    1.0,
                ],
            ],
        }
    )
    rendered = format_diff_latency_ratio_output(fake_json, meta)
    assert rendered.index("ts-train-service") < rendered.index("ts-auth-service")
    assert "21.27x" in rendered


def test_build_diff_log_templates_sql_and_formatting() -> None:
    sql, meta = build_diff_log_templates_sql({"alert_time_utc": "2026-01-11 03:47:48"})
    assert "observability.logs_1m_templates" in sql
    assert "2026-01-11 03:35:48" in sql
    assert "2026-01-11 03:45:48" in sql
    assert "2026-01-11 03:52:48" in sql

    fake_json = json.dumps(
        {
            "columns": ["container_name", "template", "pre_cnt", "post_cnt", "pre_rpm", "post_rpm"],
            "rows": [
                ["ts-ui-dashboard", "POST /login 200 353", 200, 0, 25.0, 0.0],
                ["ts-ui-dashboard", "POST /login 200 0", 0, 150, 0.0, 25.0],
                ["ts-inside-payment-service", "Order status Not allowed to Pay", 16, 12, 2.0, 2.0],
            ],
        }
    )
    rendered = format_diff_log_templates_output(fake_json, meta)
    assert "NEW 0 (0.0/m) -> 150 (25.0/m)" in rendered
    assert "GONE 200 (25.0/m) -> 0 (0.0/m)" in rendered
    assert "Order status Not allowed to Pay" not in rendered


def test_invalid_inputs_rejected() -> None:
    with pytest.raises(ValueError, match="UTC timestamp"):
        build_diff_latency_ratio_sql({"alert_time_utc": "2026-01-01; DROP TABLE logs"})
    with pytest.raises(ValueError, match="Invalid container_name"):
        build_diff_log_templates_sql({"alert_time_utc": "2026-01-01 00:00:00", "container_name": "a'; DROP TABLE x"})
