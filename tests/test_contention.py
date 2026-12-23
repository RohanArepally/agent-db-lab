"""Unit tests for contention replay extraction and guardrail XML config."""

from __future__ import annotations

from pathlib import Path

from agent_db_lab.contention import classify_query_size, extract_replay_sessions
from agent_db_lab.modal_runner import _build_mcp_user_xml


def test_classify_query_size_and_guardrail_xml() -> None:
    assert classify_query_size(500_000) == "mouse"
    assert classify_query_size(5_000_000) == "medium"
    assert classify_query_size(50_000_000) == "elephant"
    assert classify_query_size(250_000_000) == "outlier"

    xml = _build_mcp_user_xml("mcp_test", max_memory_usage_bytes=15_000_000, max_rows_to_read=150_000)
    assert "<max_memory_usage>15000000</max_memory_usage>" in xml
    assert "<max_rows_to_read>150000</max_rows_to_read>" in xml
    assert "<read_overflow_mode>throw</read_overflow_mode>" in xml


def test_extract_replay_sessions_from_existing_traces_if_present() -> None:
    exp_dir = Path("results/smoke_v3_mcp_gpt62")
    if not exp_dir.exists():
        return
    sessions = extract_replay_sessions(exp_dir, schema_variant="indexed")
    assert len(sessions) == 5
    all_classes = {q.query_class for s in sessions for b in s.batches for q in b}
    assert {"mouse", "elephant", "outlier"} <= all_classes
