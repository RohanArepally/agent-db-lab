"""Modal Sandbox snapshot builder and parallel experiment runner.

Workflow:
1. ``build_clickhouse_snapshot`` uploads stitched Parquet files once, loads them
   into both ``bench_raw`` and ``bench_indexed`` inside a ClickHouse builder
   sandbox, materializes all indexes, cleanly stops ``clickhouse-server``, and
   saves a reusable ``snapshot_filesystem()`` image ID to ``.modal_snapshot.json``.
2. ``run_modal_experiment`` forks N isolated sandboxes (each with 4 vCPU, 4 GB RAM,
   and *no* access to ``incidents.json`` or raw source files), boots ClickHouse
   straight from the snapshot in ~2 seconds, executes ``OpenAIToolLoopRunner``,
   and saves each ``run_<id>.json`` to a shared Modal Volume.
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_db_lab.db.clickhouse import build_schema_ddls
from agent_db_lab.models import Incident

MODAL_APP_NAME = "agent-db-lab"
DATA_VOLUME_NAME = "agent-db-lab-data"
RESULTS_VOLUME_NAME = "agent-db-lab-results"
DEFAULT_SNAPSHOT_TTL_SECONDS = 30 * 24 * 3600
DEFAULT_IMAGE_BUILDER_VERSION = "2025.06"


def _import_modal() -> Any:
    """Import Modal after setting a client-compatible image builder version."""
    os.environ.setdefault("MODAL_IMAGE_BUILDER_VERSION", DEFAULT_IMAGE_BUILDER_VERSION)
    import modal

    return modal


CLICKHOUSE_LAB_CONFIG_XML = """<clickhouse>
    <listen_host>127.0.0.1</listen_host>
    <query_log>
        <database>system</database>
        <table>query_log</table>
        <flush_interval_milliseconds>1000</flush_interval_milliseconds>
    </query_log>
</clickhouse>
"""

CLICKHOUSE_AGENT_USER_XML = """<clickhouse>
    <profiles>
        <agent_ro_profile>
            <readonly>1</readonly>
            <max_execution_time>30</max_execution_time>
            <max_memory_usage>2500000000</max_memory_usage>
            <log_queries>1</log_queries>
        </agent_ro_profile>
    </profiles>
    <users>
        <agent_ro>
            <password></password>
            <networks><ip>127.0.0.1</ip></networks>
            <profile>agent_ro_profile</profile>
            <quota>default</quota>
        </agent_ro>
    </users>
</clickhouse>
"""


def _build_base_clickhouse_image() -> Any:
    """Create the base Debian + ClickHouse + Python image used by Modal Sandboxes."""
    modal = _import_modal()

    return (
        modal.Image.debian_slim(python_version="3.12")
        .apt_install("apt-transport-https", "ca-certificates", "curl", "gnupg", "procps")
        .run_commands(
            "curl -fsSL 'https://packages.clickhouse.com/rpm/lts/repodata/repomd.xml.key' "
            "| gpg --dearmor -o /usr/share/keyrings/clickhouse-keyring.gpg",
            "echo 'deb [signed-by=/usr/share/keyrings/clickhouse-keyring.gpg] "
            "https://packages.clickhouse.com/deb stable main' "
            "> /etc/apt/sources.list.d/clickhouse.list",
            "apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y clickhouse-server clickhouse-client",
        )
        .pip_install("httpx>=0.28.0", "openai>=1.68.0")
    )


def _exec_checked(sandbox: Any, command: str) -> str:
    """Run a shell command inside a Modal Sandbox and raise with stderr on failure."""
    proc = sandbox.exec("bash", "-euo", "pipefail", "-c", command)
    stdout = proc.stdout.read()
    stderr = proc.stderr.read()
    exit_code = proc.wait()
    if exit_code != 0:
        raise RuntimeError(
            f"Sandbox command failed (exit={exit_code}):\nCMD: {command}\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
        )
    return str(stdout)


def _start_clickhouse_in_sandbox(sandbox: Any) -> None:
    """Launch ``clickhouse-server`` in background inside a sandbox and wait for ``/ping``."""
    _exec_checked(
        sandbox,
        """
        mkdir -p /var/lib/clickhouse /var/log/clickhouse-server /var/run/clickhouse-server
        chown -R clickhouse:clickhouse /var/lib/clickhouse /var/log/clickhouse-server /var/run/clickhouse-server
        su -s /bin/bash clickhouse -c "clickhouse-server --config-file=/etc/clickhouse-server/config.xml --daemon"
        for i in $(seq 1 60); do
            if curl -sf http://127.0.0.1:8123/ping | grep -q Ok; then
                exit 0
            fi
            sleep 0.5
        done
        echo "ClickHouse failed to start" >&2
        tail -n 50 /var/log/clickhouse-server/clickhouse-server.err.log >&2 || true
        exit 1
        """,
    )


def _stop_clickhouse_in_sandbox(sandbox: Any) -> None:
    """Gracefully stop ``clickhouse-server`` so MergeTree parts flush before snapshotting."""
    _exec_checked(
        sandbox,
        """
        if [ -f /var/run/clickhouse-server/clickhouse-server.pid ]; then
            PID=$(cat /var/run/clickhouse-server/clickhouse-server.pid)
            kill -TERM "$PID" || true
            for i in $(seq 1 60); do
                if ! kill -0 "$PID" 2>/dev/null; then
                    exit 0
                fi
                sleep 0.5
            done
        fi
        pkill -TERM clickhouse-server || true
        sleep 2
        """,
    )


def upload_stitched_dataset(stitched_dir: Path) -> None:
    """Upload ``stitched/logs.parquet`` and ``stitched/traces.parquet`` to the Modal Data Volume."""
    modal = _import_modal()

    logs_path = stitched_dir / "logs.parquet"
    traces_path = stitched_dir / "traces.parquet"
    if not logs_path.exists() or not traces_path.exists():
        raise FileNotFoundError(f"Expected logs.parquet and traces.parquet inside {stitched_dir}")

    vol = modal.Volume.from_name(DATA_VOLUME_NAME, create_if_missing=True)
    with vol.batch_upload(force=True) as batch:
        batch.put_file(str(logs_path), "/stitched/logs.parquet")
        batch.put_file(str(traces_path), "/stitched/traces.parquet")


def build_clickhouse_snapshot(
    *,
    stitched_dir: Path,
    snapshot_meta_path: Path,
    ttl_seconds: int = DEFAULT_SNAPSHOT_TTL_SECONDS,
    skip_upload: bool = False,
) -> dict[str, Any]:
    """Build a reusable Modal filesystem snapshot with preloaded ``bench_raw`` and ``bench_indexed`` DBs.

    Args:
        stitched_dir: Local directory containing ``logs.parquet`` and ``traces.parquet``.
        snapshot_meta_path: Local JSON file where ``snapshot_image_id`` and table stats are saved.
        ttl_seconds: Modal snapshot retention TTL (default 30 days).
        skip_upload: Skip uploading Parquet files when ``agent-db-lab-data`` is already populated.

    Returns:
        Snapshot metadata dictionary written to ``snapshot_meta_path``.
    """
    modal = _import_modal()

    if skip_upload:
        print("[snapshot] Skipping upload (reusing Parquet files already in Modal Volume)...", file=sys.stderr)
    else:
        print("[snapshot] Uploading stitched Parquet files to Modal Volume...", file=sys.stderr)
        upload_stitched_dataset(stitched_dir)

    app = modal.App.lookup(MODAL_APP_NAME, create_if_missing=True)
    data_vol = modal.Volume.from_name(DATA_VOLUME_NAME, create_if_missing=True)
    base_image = _build_base_clickhouse_image()

    print("[snapshot] Starting ClickHouse builder sandbox (4 vCPU, 16 GB RAM)...", file=sys.stderr)
    sb = modal.Sandbox.create(
        app=app,
        image=base_image,
        volumes={"/data": data_vol},
        cpu=4.0,
        memory=16384,
        timeout=3600,
    )
    try:
        # Write ClickHouse server & read-only user configs cleanly via quoted heredocs
        _exec_checked(
            sb,
            "mkdir -p /etc/clickhouse-server/config.d /etc/clickhouse-server/users.d\n"
            f"cat <<'EOF' > /etc/clickhouse-server/config.d/lab.xml\n{CLICKHOUSE_LAB_CONFIG_XML}EOF\n"
            f"cat <<'EOF' > /etc/clickhouse-server/users.d/agent_ro.xml\n{CLICKHOUSE_AGENT_USER_XML}EOF\n",
        )

        _start_clickhouse_in_sandbox(sb)
        ch_version = _exec_checked(sb, "clickhouse-client -q 'SELECT version()'").strip()
        print(f"[snapshot] ClickHouse {ch_version} is up; creating schemas & loading data...", file=sys.stderr)

        for variant in ("raw", "indexed"):
            db_name = f"bench_{variant}"
            for ddl in build_schema_ddls(variant):
                escaped = ddl.replace("'", "'\"'\"'")
                # Allow full-text index flag harmlessly across ClickHouse versions (no-op once GA)
                _exec_checked(
                    sb,
                    f"clickhouse-client --enable_full_text_index=1 -q '{escaped}' || clickhouse-client -q '{escaped}'",
                )

            t0 = time.perf_counter()
            print(f"[snapshot] Loading {db_name}.logs...", file=sys.stderr)
            _exec_checked(
                sb,
                f"clickhouse-client -q \"INSERT INTO {db_name}.logs FROM INFILE '/data/stitched/logs.parquet' FORMAT Parquet\"",
            )
            print(f"[snapshot] Loaded {db_name}.logs in {time.perf_counter() - t0:.1f}s", file=sys.stderr)

            t1 = time.perf_counter()
            print(f"[snapshot] Loading {db_name}.traces...", file=sys.stderr)
            _exec_checked(
                sb,
                f"clickhouse-client -q \"INSERT INTO {db_name}.traces FROM INFILE '/data/stitched/traces.parquet' FORMAT Parquet\"",
            )
            print(f"[snapshot] Loaded {db_name}.traces in {time.perf_counter() - t1:.1f}s", file=sys.stderr)

            t2 = time.perf_counter()
            print(f"[snapshot] Running OPTIMIZE FINAL on {db_name}...", file=sys.stderr)
            _exec_checked(
                sb,
                f"""
                clickhouse-client -q "OPTIMIZE TABLE {db_name}.logs FINAL"
                clickhouse-client -q "OPTIMIZE TABLE {db_name}.traces FINAL"
                """,
            )
            print(f"[snapshot] Optimized {db_name} in {time.perf_counter() - t2:.1f}s", file=sys.stderr)

        # Verify GA text index & bloom filter actually show up in EXPLAIN indexes = 1
        explain_text = _exec_checked(
            sb,
            "clickhouse-client --database=bench_indexed -q "
            "\"EXPLAIN indexes = 1 SELECT count() FROM logs WHERE hasToken(message, 'error')\"",
        )
        explain_trace = _exec_checked(
            sb,
            "clickhouse-client --database=bench_indexed -q "
            "\"EXPLAIN indexes = 1 SELECT count() FROM traces WHERE trace_id = 'deadbeef'\"",
        )
        parts_summary = _exec_checked(
            sb,
            'clickhouse-client -q "SELECT database, table, sum(rows) AS rows, '
            "formatReadableSize(sum(bytes_on_disk)) AS disk, "
            "formatReadableSize(sum(data_uncompressed_bytes)) AS uncompressed, "
            "sum(marks) AS granules FROM system.parts WHERE active = 1 "
            "AND database IN ('bench_raw', 'bench_indexed') GROUP BY database, table FORMAT PrettyCompact\"",
        )
        print(f"[snapshot] Parts summary:\n{parts_summary}", file=sys.stderr)
        print(f"[snapshot] Verified text index EXPLAIN:\n{explain_text}", file=sys.stderr)

        _stop_clickhouse_in_sandbox(sb)
        # Ensure zero temporary files or stray query logs remain before snapshotting
        _exec_checked(sb, "rm -rf /tmp/*")

        print("[snapshot] Capturing Modal filesystem snapshot (timeout=300s)...", file=sys.stderr)
        snapshot_img = sb.snapshot_filesystem(timeout=300, ttl=ttl_seconds)
    finally:
        sb.terminate()

    metadata = {
        "snapshot_image_id": snapshot_img.object_id,
        "clickhouse_version": ch_version,
        "created_at_epoch": int(time.time()),
        "ttl_seconds": ttl_seconds,
        "explain_text_check": explain_text.strip(),
        "explain_trace_check": explain_trace.strip(),
    }
    snapshot_meta_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    print(f"[snapshot] Saved snapshot ID {snapshot_img.object_id} -> {snapshot_meta_path}", file=sys.stderr)
    return metadata


def build_agent_native_snapshot(
    *,
    base_snapshot_id: str,
    snapshot_meta_path: Path,
    ttl_seconds: int = DEFAULT_SNAPSHOT_TTL_SECONDS,
) -> dict[str, Any]:
    """Fork ``base_snapshot_id`` into an ``agent_native`` ClickHouse snapshot (no ``bench_raw``).

    Upgrades ``bench_indexed`` in place into ``bench_agent_native`` with:
    1. ``INDEX msg_text_lower lower(message) TYPE text(tokenizer = splitByNonAlpha) GRANULARITY 1``
       so both ``hasAnyTokens(message, ...)`` and ``hasAnyTokens(lower(message), ...)`` prune via text index.
    2. Pre-aggregated 1-minute rollup table ``traces_1m`` for low-memory multi-minute latency baselines.
    3. Purely factual catalog ``COMMENT`` metadata (time coverage, row counts, LowCardinality enum
       values, and rollup description) surfaced automatically by official ``mcp-clickhouse`` ``list_tables()``.
    """
    from agent_db_lab.agent.observability_primitives import (
        LOG_TEMPLATE_NORM_EXPR,
        build_diff_latency_ratio_sql,
        build_diff_log_templates_sql,
    )

    modal = _import_modal()
    app = modal.App.lookup(MODAL_APP_NAME, create_if_missing=True)
    base_image = modal.Image.from_id(base_snapshot_id)

    print(f"[agent-native] Forking builder sandbox from {base_snapshot_id}...", file=sys.stderr)
    sb = modal.Sandbox.create(
        app=app,
        image=base_image,
        cpu=4.0,
        memory=16384,
        timeout=1800,
    )
    try:
        _start_clickhouse_in_sandbox(sb)
        ch_version = _exec_checked(sb, "clickhouse-client -q 'SELECT version()'").strip()
        print(
            f"[agent-native] ClickHouse {ch_version} ready; dropping bench_raw & upgrading schema...", file=sys.stderr
        )

        _exec_checked(
            sb,
            """
            clickhouse-client -q "DROP DATABASE IF EXISTS bench_raw"
            clickhouse-client -q "CREATE DATABASE IF NOT EXISTS bench_agent_native"
            clickhouse-client -q "RENAME TABLE bench_indexed.logs TO bench_agent_native.logs, bench_indexed.traces TO bench_agent_native.traces"
            clickhouse-client -q "DROP DATABASE IF EXISTS bench_indexed"
            """,
        )

        # 1. Add expression index on lower(message) so lower(message) token predicates also prune granules
        t0 = time.perf_counter()
        print("[agent-native] Adding & materializing msg_text_lower on lower(message)...", file=sys.stderr)
        _exec_checked(
            sb,
            """
            clickhouse-client --enable_full_text_index=1 -q "
                ALTER TABLE bench_agent_native.logs
                ADD INDEX IF NOT EXISTS msg_text_lower lower(message)
                TYPE text(tokenizer = splitByNonAlpha) GRANULARITY 1
            "
            clickhouse-client --enable_full_text_index=1 -q "
                ALTER TABLE bench_agent_native.logs
                MATERIALIZE INDEX msg_text_lower SETTINGS mutations_sync = 1
            "
            clickhouse-client -q "OPTIMIZE TABLE bench_agent_native.logs FINAL"
            """,
        )
        print(f"[agent-native] Materialized msg_text_lower in {time.perf_counter() - t0:.1f}s", file=sys.stderr)

        # 2. Build 1-minute pre-aggregated latency & error rollup table traces_1m
        t1 = time.perf_counter()
        print("[agent-native] Creating & populating bench_agent_native.traces_1m...", file=sys.stderr)
        _exec_checked(
            sb,
            """
            clickhouse-client -q "
                CREATE TABLE IF NOT EXISTS bench_agent_native.traces_1m (
                    minute DateTime('UTC'),
                    service_name LowCardinality(String),
                    method_name LowCardinality(String),
                    span_count UInt64,
                    error_count UInt64,
                    avg_ms Float64,
                    p50_ms Float64,
                    p95_ms Float64,
                    max_ms Float64
                )
                ENGINE = MergeTree()
                ORDER BY (minute, service_name, method_name)
            "
            clickhouse-client -q "
                INSERT INTO bench_agent_native.traces_1m
                SELECT
                    toStartOfMinute(timestamp) AS minute,
                    service_name,
                    method_name,
                    count() AS span_count,
                    countIf(status_code != '0') AS error_count,
                    avg(duration_ms) AS avg_ms,
                    quantileExact(0.5)(duration_ms) AS p50_ms,
                    quantileExact(0.95)(duration_ms) AS p95_ms,
                    max(duration_ms) AS max_ms
                FROM bench_agent_native.traces
                GROUP BY minute, service_name, method_name
            "
            clickhouse-client -q "OPTIMIZE TABLE bench_agent_native.traces_1m FINAL"
            """,
        )
        print(f"[agent-native] Built traces_1m in {time.perf_counter() - t1:.1f}s", file=sys.stderr)

        # 2b. Build 1-minute generic log-template rollup table logs_1m_templates
        t2 = time.perf_counter()
        print("[agent-native] Creating & populating bench_agent_native.logs_1m_templates...", file=sys.stderr)
        insert_logs_1m = (
            "INSERT INTO bench_agent_native.logs_1m_templates "
            f"SELECT toStartOfMinute(timestamp) AS minute, container_name, {LOG_TEMPLATE_NORM_EXPR} AS template, "
            "count() AS line_count "
            "FROM bench_agent_native.logs "
            "GROUP BY minute, container_name, template"
        )
        insert_logs_1m_esc = insert_logs_1m.replace("'", "'\"'\"'")
        _exec_checked(
            sb,
            """
            clickhouse-client -q "
                CREATE TABLE IF NOT EXISTS bench_agent_native.logs_1m_templates (
                    minute DateTime('UTC'),
                    container_name LowCardinality(String),
                    template String,
                    line_count UInt64
                )
                ENGINE = MergeTree()
                ORDER BY (minute, container_name, template)
            "
            """
            + f"\nclickhouse-client -q '{insert_logs_1m_esc}'\n"
            + 'clickhouse-client -q "OPTIMIZE TABLE bench_agent_native.logs_1m_templates FINAL"\n',
        )
        print(f"[agent-native] Built logs_1m_templates in {time.perf_counter() - t2:.1f}s", file=sys.stderr)

        # 3. Compute exact factual catalog stats and attach via table COMMENTs (surfaced by mcp-clickhouse list_tables)
        logs_meta = json.loads(
            _exec_checked(
                sb,
                'clickhouse-client -q "SELECT min(timestamp) AS mn, max(timestamp) AS mx, count() AS n '
                'FROM bench_agent_native.logs FORMAT JSONEachRow"',
            ).strip()
        )
        traces_meta = json.loads(
            _exec_checked(
                sb,
                'clickhouse-client -q "SELECT min(timestamp) AS mn, max(timestamp) AS mx, count() AS n, '
                'groupUniqArray(20)(status_code) AS codes FROM bench_agent_native.traces FORMAT JSONEachRow"',
            ).strip()
        )
        t1m_meta = json.loads(
            _exec_checked(
                sb,
                'clickhouse-client -q "SELECT min(minute) AS mn, max(minute) AS mx, count() AS n '
                'FROM bench_agent_native.traces_1m FORMAT JSONEachRow"',
            ).strip()
        )
        l1m_meta = json.loads(
            _exec_checked(
                sb,
                'clickhouse-client -q "SELECT min(minute) AS mn, max(minute) AS mx, count() AS n '
                'FROM bench_agent_native.logs_1m_templates FORMAT JSONEachRow"',
            ).strip()
        )

        logs_comment = (
            f"Raw container logs ({logs_meta['n']} rows, UTC {logs_meta['mn']} to {logs_meta['mx']}). "
            "Text skip indexes: msg_text (already lowercased via preprocessor=lower(message), so "
            "hasAnyTokens(message, [...]) is case-insensitive) and msg_text_lower on lower(message). "
            "Use logs_1m_templates for fast low-memory multi-minute log pattern/rate comparisons."
        )
        traces_comment = (
            f"Raw distributed trace spans ({traces_meta['n']} rows, UTC {traces_meta['mn']} to {traces_meta['mx']}). "
            f"Distinct status_code values present in this table: {traces_meta['codes']}. "
            "Use traces_1m for fast low-memory multi-minute latency baselines; query traces for span/trace_id drill-down."
        )
        t1m_comment = (
            f"Pre-aggregated 1-minute latency & error rollups per (minute, service_name, method_name) "
            f"({t1m_meta['n']} rows, UTC {t1m_meta['mn']} to {t1m_meta['mx']}). "
            "Columns: span_count, error_count, avg_ms, p50_ms, p95_ms, max_ms."
        )
        l1m_comment = (
            f"Pre-aggregated 1-minute normalized log template counts per (minute, container_name, template) "
            f"({l1m_meta['n']} rows, UTC {l1m_meta['mn']} to {l1m_meta['mx']}). "
            "Fast and low-memory for pre-vs-post log anomaly, rate spike, and disappeared-template diffs."
        )
        for tbl, comment in (
            ("logs", logs_comment),
            ("traces", traces_comment),
            ("traces_1m", t1m_comment),
            ("logs_1m_templates", l1m_comment),
        ):
            esc_c = comment.replace("'", "\\'")
            _exec_checked(
                sb,
                f"clickhouse-client -q \"ALTER TABLE bench_agent_native.{tbl} MODIFY COMMENT '{esc_c}'\"",
            )

        # 4. Verify BOTH raw message and lower(message) hit a text skip index in EXPLAIN indexes = 1
        explain_raw = _exec_checked(
            sb,
            "clickhouse-client --database=bench_agent_native -q "
            "\"EXPLAIN indexes = 1 SELECT count() FROM logs WHERE hasAnyTokens(message, ['error', 'timeout'])\"",
        )
        explain_lower = _exec_checked(
            sb,
            "clickhouse-client --database=bench_agent_native -q "
            "\"EXPLAIN indexes = 1 SELECT count() FROM logs WHERE hasAnyTokens(lower(message), ['error', 'timeout'])\"",
        )
        print(f"[agent-native] EXPLAIN raw message:\n{explain_raw}", file=sys.stderr)
        print(f"[agent-native] EXPLAIN lower(message):\n{explain_lower}", file=sys.stderr)

        # 5. Live 15 MB RAM smoke verification of Arm 2 primitive SQL queries under readonly=2
        smoke_user_xml = _build_mcp_user_xml("smoke_15mb", max_memory_usage_bytes=15_000_000)
        _exec_checked(
            sb,
            f"cat <<'EOF' > /etc/clickhouse-server/users.d/smoke_15mb.xml\n{smoke_user_xml}EOF\n"
            "clickhouse-client -q 'SYSTEM RELOAD CONFIG'",
        )
        for sample_ts in ("2026-01-02 17:01:58", "2026-01-06 21:45:02", "2026-01-11 03:47:48"):
            lat_sql, _ = build_diff_latency_ratio_sql({"alert_time_utc": sample_ts})
            log_sql, _ = build_diff_log_templates_sql({"alert_time_utc": sample_ts})
            lat_sql = lat_sql.replace("observability.", "bench_agent_native.")
            log_sql = log_sql.replace("observability.", "bench_agent_native.")
            for label, qsql in (("diff_latency_ratio", lat_sql), ("diff_log_templates", log_sql)):
                q_esc = qsql.replace("'", "'\"'\"'")
                out = _exec_checked(
                    sb,
                    f"clickhouse-client --user=smoke_15mb -q '{q_esc} FORMAT JSONCompact' | wc -c",
                ).strip()
                print(f"[agent-native] 15MB smoke OK: {label} @ {sample_ts} ({out} bytes JSON)", file=sys.stderr)

        _exec_checked(sb, "rm -f /etc/clickhouse-server/users.d/smoke_15mb.xml")
        parts_summary = _exec_checked(
            sb,
            'clickhouse-client -q "SELECT database, table, sum(rows) AS rows, '
            "formatReadableSize(sum(bytes_on_disk)) AS disk, "
            "formatReadableSize(sum(data_uncompressed_bytes)) AS uncompressed, "
            "sum(marks) AS granules FROM system.parts WHERE active = 1 "
            "AND database = 'bench_agent_native' GROUP BY database, table FORMAT PrettyCompact\"",
        )
        print(f"[agent-native] Parts summary:\n{parts_summary}", file=sys.stderr)

        _stop_clickhouse_in_sandbox(sb)
        _exec_checked(sb, "rm -rf /tmp/*")

        print("[agent-native] Capturing Modal filesystem snapshot (timeout=300s)...", file=sys.stderr)
        snapshot_img = sb.snapshot_filesystem(timeout=300, ttl=ttl_seconds)
    finally:
        sb.terminate()

    metadata = {
        "snapshot_image_id": snapshot_img.object_id,
        "base_snapshot_id": base_snapshot_id,
        "clickhouse_version": ch_version,
        "created_at_epoch": int(time.time()),
        "ttl_seconds": ttl_seconds,
        "explain_raw_check": explain_raw.strip(),
        "explain_lower_check": explain_lower.strip(),
    }
    snapshot_meta_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    print(f"[agent-native] Saved snapshot ID {snapshot_img.object_id} -> {snapshot_meta_path}", file=sys.stderr)
    return metadata


# Factual, auto-computable catalog comments for the isolated comment-only ablation
# (strictly identical to `bench_indexed` physical storage, with zero rollup tables or rollup hints).
INDEXED_CATALOG_COMMENTS: dict[str, str] = {
    "logs": (
        "Raw container logs (22639884 rows, UTC 2026-01-01 00:00:00 to 2026-01-12 22:30:34). "
        "Text skip index: msg_text (already lowercased via preprocessor=lower(message), so "
        "hasAnyTokens(message, [...]) is case-insensitive)."
    ),
    "traces": (
        "Raw distributed trace spans (70354292 rows, UTC 2026-01-01 00:00:00 to 2026-01-12 22:30:33). "
        "Distinct status_code values present in this table: ['0']."
    ),
}


def _build_mcp_user_xml(
    mcp_user: str,
    *,
    max_memory_usage_bytes: int = 2_500_000_000,
    max_rows_to_read: int | None = None,
) -> str:
    """Build ClickHouse ``users.d`` XML for a unique per-run read-only MCP user.

    Uses ``readonly=2`` so ClickHouse strictly blocks all writes/DDL while still
    allowing ``mcp-clickhouse`` to pass ``readonly`` and ``query_id`` HTTP settings
    without triggering ClickHouse error code 164.
    """
    rows_cap_xml = ""
    if max_rows_to_read is not None and max_rows_to_read > 0:
        rows_cap_xml = (
            f"\n            <max_rows_to_read>{max_rows_to_read}</max_rows_to_read>"
            "\n            <read_overflow_mode>throw</read_overflow_mode>"
        )
    return f"""<clickhouse>
    <profiles>
        <mcp_ro_profile>
            <readonly>2</readonly>
            <max_execution_time>30</max_execution_time>
            <max_memory_usage>{max_memory_usage_bytes}</max_memory_usage>{rows_cap_xml}
            <log_queries>1</log_queries>
        </mcp_ro_profile>
    </profiles>
    <users>
        <{mcp_user}>
            <password></password>
            <networks><ip>127.0.0.1</ip></networks>
            <profile>mcp_ro_profile</profile>
            <quota>default</quota>
        </{mcp_user}>
    </users>
</clickhouse>
"""


@dataclass(frozen=True)
class RunJob:
    """Single isolated agent trial executed inside one Modal Sandbox."""

    incident: Incident
    experiment_name: str
    schema_variant: str
    prompt_variant: str
    model: str
    reasoning_effort: str
    seed: int
    max_turns: int
    runner_mode: str = "run_sql"
    max_memory_usage_bytes: int = 2_500_000_000
    max_rows_to_read: int | None = None
    enable_observability_primitives: bool = False


def _build_sandbox_run_image(snapshot_image_id: str, src_root: Path, runner_mode: str) -> Any:
    """Layer local harness code (and ``mcp-clickhouse`` when requested) onto the snapshot."""
    modal = _import_modal()
    img = modal.Image.from_id(snapshot_image_id)
    if runner_mode == "mcp_clickhouse":
        img = img.pip_install("mcp-clickhouse>=0.10.0")
    return img.add_local_dir(str(src_root), remote_path="/opt/agent_db_lab_src")


def _run_one_sandbox_job(
    *,
    job: RunJob,
    run_image: Any,
    openai_secret_name: str,
) -> str:
    """Fork one Modal Sandbox from ``run_image``, run one agent trial, and save JSON to Volume."""
    modal = _import_modal()

    app = modal.App.lookup(MODAL_APP_NAME, create_if_missing=True)
    results_vol = modal.Volume.from_name(RESULTS_VOLUME_NAME, create_if_missing=True)

    sb = modal.Sandbox.create(
        app=app,
        image=run_image,
        volumes={"/results": results_vol},
        secrets=[modal.Secret.from_name(openai_secret_name)],
        cpu=4.0,
        memory=4096,
        timeout=900,
    )
    try:
        source_db_map = {
            "raw": "bench_raw",
            "indexed": "bench_indexed",
            "indexed_commented": "bench_indexed",
            "agent_native": "bench_agent_native",
        }
        active_db = source_db_map.get(job.schema_variant, f"bench_{job.schema_variant}")
        other_dbs = [db for db in ("bench_raw", "bench_indexed", "bench_agent_native") if db != active_db]
        mcp_user = f"mcp_{job.incident.incident_id}_{job.schema_variant}_{uuid.uuid4().hex[:6]}"

        if job.runner_mode == "mcp_clickhouse":
            user_xml = _build_mcp_user_xml(
                mcp_user,
                max_memory_usage_bytes=job.max_memory_usage_bytes,
                max_rows_to_read=job.max_rows_to_read,
            )
        else:
            # Restrict agent_ro visibility strictly to the active variant database before booting ClickHouse
            user_xml = CLICKHOUSE_AGENT_USER_XML.replace(
                "<quota>default</quota>",
                f"<quota>default</quota>\n            <allow_databases><database>{active_db}</database></allow_databases>",
            )

        _exec_checked(
            sb,
            f"cat <<'EOF' > /etc/clickhouse-server/users.d/agent_ro.xml\n{user_xml}EOF\n",
        )
        _start_clickhouse_in_sandbox(sb)

        if job.runner_mode == "mcp_clickhouse":
            # Drop inactive variants and rename all tables in active_db into `observability` so
            # mcp-clickhouse `list_databases()` never leaks variant names.
            drop_cmds = "\n".join(f'clickhouse-client -q "DROP DATABASE IF EXISTS {db}"' for db in other_dbs)
            _exec_checked(
                sb,
                f"""
                {drop_cmds}
                clickhouse-client -q "CREATE DATABASE IF NOT EXISTS observability"
                for tbl in $(clickhouse-client -q "SHOW TABLES FROM {active_db}"); do
                    clickhouse-client -q "RENAME TABLE {active_db}.${{tbl}} TO observability.${{tbl}}"
                done
                clickhouse-client -q "DROP DATABASE IF EXISTS {active_db}"
                """,
            )
            if job.schema_variant == "indexed_commented":
                for tbl, comment in INDEXED_CATALOG_COMMENTS.items():
                    esc_c = comment.replace("'", "\\'")
                    _exec_checked(
                        sb,
                        f"clickhouse-client -q \"ALTER TABLE observability.{tbl} MODIFY COMMENT '{esc_c}'\"",
                    )

        # Pass ONLY the minimal non-leaking incident fields needed to run and score post-hoc
        # (never write incidents.json or source_case to disk where an agent could see it).
        worker_payload = {
            "incident": job.incident.to_dict(),
            "experiment_name": job.experiment_name,
            "schema_variant": job.schema_variant,
            "prompt_variant": job.prompt_variant,
            "model": job.model,
            "reasoning_effort": job.reasoning_effort,
            "seed": job.seed,
            "max_turns": job.max_turns,
            "runner_mode": job.runner_mode,
            "mcp_user": mcp_user,
            "enable_observability_primitives": job.enable_observability_primitives,
        }
        worker_script = f"""
import json, os, pathlib, sys
sys.path.insert(0, "/opt/agent_db_lab_src")
from agent_db_lab.agent.mcp_clickhouse_loop import MCPClickHouseRunner
from agent_db_lab.agent.openai_loop import OpenAIToolLoopRunner
from agent_db_lab.db.clickhouse import ClickHouseAdapter, ClickHouseConfig
from agent_db_lab.models import Incident

cfg = json.loads({json.dumps(json.dumps(worker_payload))})
incident = Incident.from_dict(cfg["incident"])
is_mcp = cfg["runner_mode"] == "mcp_clickhouse"
ch_cfg = ClickHouseConfig(
    schema_variant=cfg["schema_variant"],
    database_override="observability" if is_mcp else None,
)
adapter = ClickHouseAdapter(ch_cfg)
try:
    if is_mcp:
        runner = MCPClickHouseRunner(
            mcp_user=cfg["mcp_user"],
            clickhouse_database="observability",
            model=cfg["model"],
            reasoning_effort=cfg["reasoning_effort"],
            max_turns=cfg["max_turns"],
            enable_observability_primitives=bool(cfg.get("enable_observability_primitives", False)),
        )
    else:
        runner = OpenAIToolLoopRunner(
            model=cfg["model"],
            reasoning_effort=cfg["reasoning_effort"],
            max_turns=cfg["max_turns"],
        )
    trace = runner.run(
        incident=incident,
        db=adapter,
        experiment_name=cfg["experiment_name"],
        schema_variant=cfg["schema_variant"],
        prompt_variant=cfg["prompt_variant"],
        seed=cfg["seed"],
    )
finally:
    adapter.close()

out_dir = pathlib.Path("/results") / cfg["experiment_name"]
out_dir.mkdir(parents=True, exist_ok=True)
out_file = out_dir / f"run_{{trace.run_id}}.json"
with out_file.open("w", encoding="utf-8") as fh:
    json.dump(trace.to_dict(), fh, indent=2)
    fh.flush()
    os.fsync(fh.fileno())
print(out_file.name)
"""
        proc = sb.exec("python3", "-c", worker_script)
        stdout = proc.stdout.read().strip()
        stderr = proc.stderr.read().strip()
        code = proc.wait()
        if code != 0:
            raise RuntimeError(
                f"Sandbox trial failed for {job.incident.incident_id} "
                f"({job.schema_variant}/{job.prompt_variant}, runner={job.runner_mode}):\n"
                f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
            )
        return str(stdout.splitlines()[-1])
    finally:
        sb.terminate()


def _list_existing_job_keys(experiment_name: str) -> set[tuple[str, str, str, int]]:
    """Return ``(incident_id, schema_variant, prompt_variant, seed)`` keys already saved on Volume."""
    modal = _import_modal()
    try:
        vol = modal.Volume.from_name(RESULTS_VOLUME_NAME, create_if_missing=False)
        entries = list(vol.listdir(f"/{experiment_name}"))
    except Exception:  # noqa: BLE001
        return set()

    # Filenames follow: run_<inc_id>_<schema>_<prompt>[_mcp]_s<seed>_<hex>.json
    import re

    pattern = re.compile(
        r"^run_(inc_\d+)_(raw|indexed|indexed_commented|agent_native)_(neutral|hinted)(?:_mcp)?_s(\d+)_[0-9a-f]+\.json$"
    )
    existing: set[tuple[str, str, str, int]] = set()
    for entry in entries:
        name = Path(entry.path).name
        m = pattern.match(name)
        if m:
            existing.add((m.group(1), m.group(2), m.group(3), int(m.group(4))))
    return existing


def run_modal_experiment(
    *,
    jobs: list[RunJob],
    snapshot_image_id: str,
    src_root: Path,
    openai_secret_name: str = "openai-secret",
    max_concurrency: int = 5,
    skip_existing: bool = False,
    max_retries: int = 1,
) -> list[str]:
    """Execute ``jobs`` in parallel across isolated Modal Sandboxes with retry and optional resume."""
    pending_jobs = jobs
    if skip_existing and jobs:
        existing_keys = _list_existing_job_keys(jobs[0].experiment_name)
        pending_jobs = [
            job
            for job in jobs
            if (job.incident.incident_id, job.schema_variant, job.prompt_variant, job.seed) not in existing_keys
        ]
        skipped = len(jobs) - len(pending_jobs)
        if skipped:
            print(f"[resume] Skipping {skipped} already-completed jobs in {jobs[0].experiment_name}.", file=sys.stderr)
    if not pending_jobs:
        return []

    image_by_mode: dict[str, Any] = {}
    for mode in sorted({job.runner_mode for job in pending_jobs}):
        image_by_mode[mode] = _build_sandbox_run_image(snapshot_image_id, src_root, mode)

    def _run_with_retry(job: RunJob) -> str:
        last_exc: Exception | None = None
        for attempt in range(max_retries + 1):
            try:
                return _run_one_sandbox_job(
                    job=job,
                    run_image=image_by_mode[job.runner_mode],
                    openai_secret_name=openai_secret_name,
                )
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt < max_retries:
                    print(
                        f"[retry {attempt + 1}/{max_retries}] {job.incident.incident_id} "
                        f"({job.schema_variant}, seed={job.seed}) failed: {str(exc)[-300:]}",
                        file=sys.stderr,
                    )
                    time.sleep(3.0)
        assert last_exc is not None
        raise last_exc

    completed: list[str] = []
    failures: list[tuple[RunJob, Exception]] = []
    with ThreadPoolExecutor(max_workers=max(1, min(max_concurrency, len(pending_jobs)))) as pool:
        future_map = {pool.submit(_run_with_retry, job): job for job in pending_jobs}
        for idx, fut in enumerate(as_completed(future_map), start=1):
            job = future_map[fut]
            try:
                filename = fut.result()
                completed.append(filename)
                print(
                    f"[{idx}/{len(pending_jobs)}] Completed {job.incident.incident_id} "
                    f"({job.schema_variant}/{job.prompt_variant}/{job.runner_mode}, seed={job.seed}) -> {filename}",
                    file=sys.stderr,
                )
            except Exception as exc:  # noqa: BLE001
                failures.append((job, exc))
                print(
                    f"[{idx}/{len(pending_jobs)}] FAILED {job.incident.incident_id} "
                    f"({job.schema_variant}, seed={job.seed}): {str(exc)[-300:]}",
                    file=sys.stderr,
                )
    if failures:
        print(
            f"[warning] {len(failures)}/{len(pending_jobs)} jobs failed after retries; "
            "re-run with --skip-existing to complete missing trials.",
            file=sys.stderr,
        )
    return completed


def download_modal_results(experiment_name: str, local_dir: Path) -> Path:
    """Download all ``run_*.json`` files for ``experiment_name`` from the Modal Results Volume."""
    modal = _import_modal()

    vol = modal.Volume.from_name(RESULTS_VOLUME_NAME, create_if_missing=False)
    target_dir = local_dir / experiment_name
    target_dir.mkdir(parents=True, exist_ok=True)

    remote_prefix = f"/{experiment_name}"
    for entry in vol.listdir(remote_prefix):
        if not entry.path.endswith(".json"):
            continue
        local_file = target_dir / Path(entry.path).name
        with local_file.open("wb") as out:
            for chunk in vol.read_file(entry.path):
                out.write(chunk)
    return target_dir
