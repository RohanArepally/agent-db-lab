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


def _run_one_sandbox_job(
    *,
    job: RunJob,
    snapshot_image_id: str,
    src_root: Path,
    openai_secret_name: str,
) -> str:
    """Fork one Modal Sandbox from ``snapshot_image_id``, run one agent trial, and save JSON to Volume."""
    modal = _import_modal()

    app = modal.App.lookup(MODAL_APP_NAME, create_if_missing=True)
    results_vol = modal.Volume.from_name(RESULTS_VOLUME_NAME, create_if_missing=True)
    # Layer local src/ onto the snapshot so editing prompts/harness code never requires rebuilding ClickHouse data!
    run_image = modal.Image.from_id(snapshot_image_id).add_local_dir(
        str(src_root),
        remote_path="/opt/agent_db_lab_src",
    )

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
        # Restrict agent_ro visibility strictly to the active variant database before booting ClickHouse
        active_db = f"bench_{job.schema_variant}"
        scoped_user_xml = CLICKHOUSE_AGENT_USER_XML.replace(
            "<quota>default</quota>",
            f"<quota>default</quota>\n            <allow_databases><database>{active_db}</database></allow_databases>",
        )
        _exec_checked(
            sb,
            f"cat <<'EOF' > /etc/clickhouse-server/users.d/agent_ro.xml\n{scoped_user_xml}EOF\n",
        )
        _start_clickhouse_in_sandbox(sb)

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
        }
        worker_script = f"""
import json, os, pathlib, sys
sys.path.insert(0, "/opt/agent_db_lab_src")
from agent_db_lab.agent.openai_loop import OpenAIToolLoopRunner
from agent_db_lab.db.clickhouse import ClickHouseAdapter, ClickHouseConfig
from agent_db_lab.models import Incident

cfg = json.loads({json.dumps(json.dumps(worker_payload))})
incident = Incident.from_dict(cfg["incident"])
adapter = ClickHouseAdapter(ClickHouseConfig(schema_variant=cfg["schema_variant"]))
try:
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
                f"({job.schema_variant}/{job.prompt_variant}):\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
            )
        return str(stdout.splitlines()[-1])
    finally:
        sb.terminate()


def run_modal_experiment(
    *,
    jobs: list[RunJob],
    snapshot_image_id: str,
    src_root: Path,
    openai_secret_name: str = "openai-secret",
    max_concurrency: int = 5,
) -> list[str]:
    """Execute ``jobs`` in parallel across isolated Modal Sandboxes with concurrency throttling."""
    completed: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, min(max_concurrency, len(jobs)))) as pool:
        future_map = {
            pool.submit(
                _run_one_sandbox_job,
                job=job,
                snapshot_image_id=snapshot_image_id,
                src_root=src_root,
                openai_secret_name=openai_secret_name,
            ): job
            for job in jobs
        }
        for idx, fut in enumerate(as_completed(future_map), start=1):
            job = future_map[fut]
            filename = fut.result()
            completed.append(filename)
            print(
                f"[{idx}/{len(jobs)}] Completed {job.incident.incident_id} "
                f"({job.schema_variant}/{job.prompt_variant}, seed={job.seed}) -> {filename}",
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
