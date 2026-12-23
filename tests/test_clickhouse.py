"""Unit tests for ClickHouse DDL builders, EXPLAIN parser, and result formatting."""

from __future__ import annotations

import pytest

from agent_db_lab.db.clickhouse import build_schema_ddls, format_rows_for_agent, parse_explain_indexes


def test_build_schema_ddls_variants_expose_identical_table_names() -> None:
    raw_ddls = "\n".join(build_schema_ddls("raw"))
    idx_ddls = "\n".join(build_schema_ddls("indexed"))

    assert "bench_raw.logs" in raw_ddls
    assert "bench_raw.traces" in raw_ddls
    assert "TYPE text" not in raw_ddls

    assert "bench_indexed.logs" in idx_ddls
    assert "bench_indexed.traces" in idx_ddls
    assert "preprocessor = lower(message)" in idx_ddls
    assert "INDEX ts_minmax timestamp TYPE minmax" in idx_ddls
    assert "INDEX trace_id_bf trace_id TYPE bloom_filter" in idx_ddls
    assert "INDEX status_set status_code TYPE set(100)" in idx_ddls

    with pytest.raises(ValueError, match="Unknown schema variant"):
        build_schema_ddls("invalid")


def test_parse_explain_indexes_detects_full_scan_vs_pruning() -> None:
    full_scan_explain = """
    Expression ((Project names + Projection))
      ReadFromMergeTree (bench_raw.logs)
      Indexes:
        PrimaryKey
          Condition: true
          Parts: 1/1
          Granules: 250/250
    """
    summary = parse_explain_indexes(full_scan_explain)
    assert summary.primary_key_used is False
    assert summary.secondary_indexes_used == []
    assert summary.selected_granules == 250
    assert summary.total_granules == 250

    indexed_explain = """
    Expression ((Project names + Projection))
      ReadFromMergeTree (bench_indexed.logs)
      Indexes:
        PrimaryKey
          Keys:
            toStartOfHour(timestamp)
            timestamp
          Condition: and((timestamp in [1767225600, 1767226800]))
          Parts: 1/1
          Granules: 40/250
        Skip
          Name: msg_text
          Description: text GRANULARITY 1
          Parts: 1/1
          Granules: 6/40
    """
    idx_summary = parse_explain_indexes(indexed_explain)
    assert idx_summary.primary_key_used is True
    assert idx_summary.secondary_indexes_used == ["msg_text"]
    assert idx_summary.selected_granules == 6
    assert idx_summary.total_granules == 250

    legacy_type_explain = """
    ReadFromMergeTree (bench_indexed.traces)
    Indexes:
      Type: PrimaryKey
        Condition: true
        Granules: 500/500
      Type: Skip
        Name: trace_id_bf
        Condition: (trace_id = 'abc')
        Granules: 3/500
    """
    trace_summary = parse_explain_indexes(legacy_type_explain)
    assert trace_summary.primary_key_used is False
    assert trace_summary.secondary_indexes_used == ["trace_id_bf"]
    assert trace_summary.selected_granules == 3
    assert trace_summary.total_granules == 500

    # ClickHouse 26.11+ direct inverted text index count optimization
    ch26_direct_text_explain = """
    Output: count()

    Aggregating
    │  Keys:
    │  Aggregates: count()
    └──ReadFromTextIndexCount (Trivial count from text index (msg_text, token = "error"))
    """
    direct_summary = parse_explain_indexes(ch26_direct_text_explain)
    assert direct_summary.secondary_indexes_used == ["msg_text"]
    assert direct_summary.selected_granules == 0

    # ClickHouse 26.11+ JoinLazyColumnsStep wraps ReadFromMergeTree with leading `│`
    lazy_explain = """
    JoinLazyColumnsStep
    ├──Limit (preliminary LIMIT)
    │  └──ReadFromMergeTree (bench_indexed.logs)
    │        Indexes:
    │          PrimaryKey
    │            Condition: and((timestamp in [1767373300, +Inf)))
    │            Parts: 1/1
    │            Granules: 11/2875
    │          Skip
    │            Name: ts_minmax
    │            Condition: and((timestamp in [1767373300, +Inf)))
    │            Parts: 1/1
    │            Granules: 11/11
    │          Skip
    │            Name: <Combined skip indexes>
    │            Parts: 1/1
    │            Granules: 11/11
    └──LazilyReadFromMergeTree
    """
    lazy_summary = parse_explain_indexes(lazy_explain)
    assert lazy_summary.primary_key_used is True
    assert lazy_summary.secondary_indexes_used == ["ts_minmax"]
    assert lazy_summary.selected_granules == 11
    assert lazy_summary.total_granules == 2875


def test_format_rows_for_agent_truncates_by_rows_and_chars() -> None:
    rows = [{"id": i, "message": f"row-{i} " + ("x" * 50)} for i in range(25)]
    text, shown, truncated = format_rows_for_agent(rows, total_rows=250, max_rows=10, max_chars=16_000)
    assert shown == 10
    assert truncated is True
    assert "[truncated: showing 10 of 250 rows]" in text

    text_char_cap, shown_cap, truncated_cap = format_rows_for_agent(rows, total_rows=25, max_rows=25, max_chars=220)
    assert shown_cap < 10
    assert truncated_cap is True
    assert "[truncated:" in text_char_cap

    empty_text, empty_shown, empty_trunc = format_rows_for_agent([], total_rows=0, max_rows=10, max_chars=1000)
    assert empty_text == "(0 rows returned)"
    assert empty_shown == 0
    assert empty_trunc is False
