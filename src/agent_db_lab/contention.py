"""Multi-agent ClickHouse concurrency contention replay harness.

Replays real captured parallel query batches from recorded ``RunTrace`` JSONs
against a single constrained ClickHouse Modal Sandbox across escalating agent
concurrency levels (e.g. solo, 10 agents, 30 agents, and 30 agents with
unbounded outlier queries) to measure empirical mouse-vs-elephant latency,
CPU wait, memory pressure, and ClickHouse error rates (``Code: 202`` / ``241``).
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from agent_db_lab.modal_runner import (
    CLICKHOUSE_LAB_CONFIG_XML,
    MODAL_APP_NAME,
    _build_mcp_user_xml,
    _exec_checked,
    _import_modal,
    _start_clickhouse_in_sandbox,
)
from agent_db_lab.viewer import load_run_traces


@dataclass(frozen=True)
class ReplayQuery:
    """Single real SQL statement extracted from a recorded agent trace."""

    sql: str
    query_class: str  # "mouse" | "medium" | "elephant" | "outlier"
    baseline_read_bytes: int
    source_run_id: str
    turn_idx: int
    call_idx: int


@dataclass(frozen=True)
class ReplaySession:
    """One recorded agent's ordered sequence of parallel SQL batches."""

    source_run_id: str
    incident_id: str
    batches: list[list[ReplayQuery]]


def classify_query_size(read_bytes: int) -> str:
    """Bucket a query by its solo uncompressed ``read_bytes``."""
    mb = read_bytes / 1_000_000.0
    if mb < 1.0:
        return "mouse"
    if mb < 10.0:
        return "medium"
    if mb < 100.0:
        return "elephant"
    return "outlier"


def extract_replay_sessions(
    experiment_dir: Path,
    *,
    schema_variant: str = "indexed",
) -> list[ReplaySession]:
    """Load real per-turn parallel SQL batches from ``run_*.json`` traces."""
    traces = load_run_traces(experiment_dir)
    sessions: list[ReplaySession] = []
    for trace in traces:
        if trace.schema_variant != schema_variant:
            continue
        batches: list[list[ReplayQuery]] = []
        for turn in trace.turns:
            batch: list[ReplayQuery] = []
            for q in turn.queries:
                if q.sql.strip().upper().startswith("MCP:") or q.error is not None:
                    continue
                batch.append(
                    ReplayQuery(
                        sql=q.sql,
                        query_class=classify_query_size(q.telemetry.read_bytes),
                        baseline_read_bytes=q.telemetry.read_bytes,
                        source_run_id=trace.run_id,
                        turn_idx=turn.turn_idx,
                        call_idx=q.call_idx_in_turn,
                    )
                )
            if batch:
                batches.append(batch)
        if batches:
            sessions.append(
                ReplaySession(
                    source_run_id=trace.run_id,
                    incident_id=trace.incident_id,
                    batches=batches,
                )
            )
    return sessions


def run_modal_contention_replay(
    *,
    experiment_dir: Path,
    snapshot_image_id: str,
    output_path: Path,
    schema_variant: str = "indexed",
    cpu: float = 4.0,
    memory_mb: int = 4096,
    max_concurrent_queries: int = 100,
    max_memory_usage_bytes: int = 2_500_000_000,
) -> dict[str, Any]:
    """Replay captured agent trajectories concurrently inside one ClickHouse Modal Sandbox."""
    sessions = extract_replay_sessions(experiment_dir, schema_variant=schema_variant)
    if not sessions:
        raise ValueError(f"No matching {schema_variant!r} traces found in {experiment_dir}")

    modal = _import_modal()
    app = modal.App.lookup(MODAL_APP_NAME, create_if_missing=True)
    img = modal.Image.from_id(snapshot_image_id)

    print(
        f"[contention] Booting 1 ClickHouse sandbox ({cpu} vCPU, {memory_mb} MB RAM, "
        f"max_concurrent_queries={max_concurrent_queries}) for {len(sessions)} captured trajectories...",
        file=sys.stderr,
    )
    sb = modal.Sandbox.create(
        app=app,
        image=img,
        cpu=cpu,
        memory=memory_mb,
        timeout=600,
    )
    try:
        active_db = f"bench_{schema_variant}"
        other_db = "bench_indexed" if schema_variant == "raw" else "bench_raw"
        replay_user = "replay_ro"

        server_xml = CLICKHOUSE_LAB_CONFIG_XML.replace(
            "</clickhouse>",
            f"    <max_concurrent_queries>{max_concurrent_queries}</max_concurrent_queries>\n</clickhouse>",
        )
        user_xml = _build_mcp_user_xml(replay_user, max_memory_usage_bytes=max_memory_usage_bytes)
        _exec_checked(
            sb,
            f"cat <<'EOF' > /etc/clickhouse-server/config.d/lab.xml\n{server_xml}EOF\n"
            f"cat <<'EOF' > /etc/clickhouse-server/users.d/agent_ro.xml\n{user_xml}EOF\n",
        )
        _start_clickhouse_in_sandbox(sb)
        _exec_checked(
            sb,
            f"""
            clickhouse-client -q "DROP DATABASE IF EXISTS {other_db}"
            clickhouse-client -q "CREATE DATABASE IF NOT EXISTS observability"
            clickhouse-client -q "RENAME TABLE {active_db}.logs TO observability.logs, {active_db}.traces TO observability.traces"
            clickhouse-client -q "DROP DATABASE IF EXISTS {active_db}"
            """,
        )

        payload = {
            "replay_user": replay_user,
            "sessions": [asdict(s) for s in sessions],
            "stages": [
                {"name": "solo_1agent", "n_agents": 1, "serial_only": True, "include_outliers": True, "pause_s": 0.0},
                {
                    "name": "agents_10_no_outlier",
                    "n_agents": 10,
                    "serial_only": False,
                    "include_outliers": False,
                    "pause_s": 0.15,
                },
                {
                    "name": "agents_30_no_outlier",
                    "n_agents": 30,
                    "serial_only": False,
                    "include_outliers": False,
                    "pause_s": 0.15,
                },
                {
                    "name": "agents_30_with_outlier",
                    "n_agents": 30,
                    "serial_only": False,
                    "include_outliers": True,
                    "pause_s": 0.15,
                },
                {
                    "name": "agents_50_with_outlier",
                    "n_agents": 50,
                    "serial_only": False,
                    "include_outliers": True,
                    "pause_s": 0.10,
                },
            ],
        }

        runner_script = f"""
import json, re, time, uuid
from concurrent.futures import ThreadPoolExecutor
import httpx

cfg = json.loads({json.dumps(json.dumps(payload))})
replay_user = cfg["replay_user"]
sessions = cfg["sessions"]

def parse_ch_error_code(text: str) -> int:
    m = re.search(r"Code:\\s*(\\d+)", text)
    return int(m.group(1)) if m else -1

def run_sql_once(client: httpx.Client, sql: str, qid: str) -> tuple[float, int, str | None]:
    t0 = time.perf_counter()
    try:
        resp = client.post(
            "/",
            params={{"database": "observability", "query_id": qid, "default_format": "Null"}},
            headers={{"X-ClickHouse-User": replay_user}},
            content=sql.encode("utf-8"),
        )
        wall_ms = (time.perf_counter() - t0) * 1000.0
        if resp.status_code == 200:
            return wall_ms, 0, None
        return wall_ms, parse_ch_error_code(resp.text), resp.text.strip()[:300]
    except Exception as exc:
        wall_ms = (time.perf_counter() - t0) * 1000.0
        return wall_ms, -2, str(exc)[:300]

# Warmup pass (1 serial pass of bounded queries so cold boot page-cache noise doesn't skew solo baseline)
with httpx.Client(base_url="http://127.0.0.1:8123", timeout=60.0) as warm_client:
    for s in sessions:
        for batch in s["batches"]:
            for q in batch:
                if q["query_class"] != "outlier":
                    run_sql_once(warm_client, q["sql"], f"warm_{{uuid.uuid4().hex[:8]}}")

stage_results = []
all_records = []

for stage in cfg["stages"]:
    st_name = stage["name"]
    n_agents = int(stage["n_agents"])
    serial_only = bool(stage["serial_only"])
    include_outliers = bool(stage["include_outliers"])
    pause_s = float(stage["pause_s"])
    st_records = []

    st_t0 = time.perf_counter()
    if serial_only:
        with httpx.Client(base_url="http://127.0.0.1:8123", timeout=60.0) as client:
            for s_idx, s in enumerate(sessions):
                for b_idx, batch in enumerate(s["batches"]):
                    for c_idx, q in enumerate(batch):
                        if not include_outliers and q["query_class"] == "outlier":
                            continue
                        qid = f"{{st_name}}_a{{s_idx}}_b{{b_idx}}_c{{c_idx}}_{{uuid.uuid4().hex[:6]}}"
                        wall_ms, err_code, err_text = run_sql_once(client, q["sql"], qid)
                        st_records.append({{
                            "stage": st_name,
                            "query_id": qid,
                            "agent_idx": s_idx,
                            "batch_idx": b_idx,
                            "batch_size": len(batch),
                            "query_class": q["query_class"],
                            "baseline_read_bytes": q["baseline_read_bytes"],
                            "client_wall_ms": round(wall_ms, 2),
                            "error_code": err_code,
                            "error_text": err_text,
                        }})
    else:
        # Shared high-limit client pool so httpx never artificially throttles concurrency
        limits = httpx.Limits(max_connections=300, max_keepalive_connections=150)
        with httpx.Client(base_url="http://127.0.0.1:8123", timeout=60.0, limits=limits) as client:
            # Flat query worker pool so 30 agents x up to 5 parallel queries can all be in-flight at once
            with ThreadPoolExecutor(max_workers=200) as q_pool:
                def run_agent(agent_idx: int):
                    sess = sessions[agent_idx % len(sessions)]
                    local_recs = []
                    # Slight stagger (0..0.3s) so agents overlap organically across turns
                    time.sleep((agent_idx % 10) * 0.03)
                    for b_idx, batch in enumerate(sess["batches"]):
                        filtered = [q for q in batch if include_outliers or q["query_class"] != "outlier"]
                        if not filtered:
                            continue
                        futs = []
                        b_t0 = time.perf_counter()
                        for c_idx, q in enumerate(filtered):
                            qid = f"{{st_name}}_a{{agent_idx}}_b{{b_idx}}_c{{c_idx}}_{{uuid.uuid4().hex[:6]}}"
                            futs.append((q, qid, q_pool.submit(run_sql_once, client, q["sql"], qid)))
                        for q, qid, fut in futs:
                            wall_ms, err_code, err_text = fut.result()
                            local_recs.append({{
                                "stage": st_name,
                                "query_id": qid,
                                "agent_idx": agent_idx,
                                "batch_idx": b_idx,
                                "batch_size": len(filtered),
                                "query_class": q["query_class"],
                                "baseline_read_bytes": q["baseline_read_bytes"],
                                "client_wall_ms": round(wall_ms, 2),
                                "error_code": err_code,
                                "error_text": err_text,
                            }})
                        batch_wall_ms = (time.perf_counter() - b_t0) * 1000.0
                        for rec in local_recs[-len(filtered):]:
                            rec["batch_wall_ms"] = round(batch_wall_ms, 2)
                        if pause_s > 0:
                            time.sleep(pause_s)
                    return local_recs

                with ThreadPoolExecutor(max_workers=n_agents) as agent_pool:
                    agent_futs = [agent_pool.submit(run_agent, i) for i in range(n_agents)]
                    for af in agent_futs:
                        st_records.extend(af.result())

    st_wall_s = round(time.perf_counter() - st_t0, 2)
    stage_results.append({{"stage": st_name, "n_agents": n_agents, "stage_wall_s": st_wall_s, "total_queries": len(st_records)}})
    all_records.extend(st_records)

# Flush system.query_log once and enrich all replayed queries with server-side metrics
with httpx.Client(base_url="http://127.0.0.1:8123", timeout=60.0) as admin:
    admin.post("/", headers={{"X-ClickHouse-User": "default"}}, content=b"SYSTEM FLUSH LOGS")
    log_sql = f'''
        SELECT
            query_id,
            query_duration_ms,
            read_rows,
            read_bytes,
            memory_usage,
            exception_code,
            ProfileEvents['OSCPUWaitMicroseconds'] AS cpu_wait_us,
            ProfileEvents['OSCPUVirtualTimeMicroseconds'] AS cpu_virt_us,
            ProfileEvents['MarkCacheHits'] AS mark_hits,
            ProfileEvents['MarkCacheMisses'] AS mark_misses,
            ProfileEvents['ReadCompressedBytes'] AS comp_bytes
        FROM system.query_log
        WHERE user = '{{replay_user}}'
          AND is_initial_query = 1
          AND type IN ('QueryFinish', 'ExceptionWhileProcessing', 'ExceptionBeforeStart')
        FORMAT JSONEachRow
    '''
    resp = admin.post("/", headers={{"X-ClickHouse-User": "default"}}, content=log_sql.encode("utf-8"))
    by_qid = {{}}
    for line in resp.text.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        by_qid[row["query_id"]] = row

for rec in all_records:
    row = by_qid.get(rec["query_id"])
    if row:
        rec["ch_duration_ms"] = float(row.get("query_duration_ms", 0))
        rec["memory_usage_bytes"] = int(row.get("memory_usage", 0))
        rec["read_bytes"] = int(row.get("read_bytes", 0))
        rec["cpu_wait_ms"] = round(int(row.get("cpu_wait_us", 0)) / 1000.0, 2)
        rec["cpu_virt_ms"] = round(int(row.get("cpu_virt_us", 0)) / 1000.0, 2)
        rec["mark_hits"] = int(row.get("mark_hits", 0))
        rec["mark_misses"] = int(row.get("mark_misses", 0))
        rec["comp_bytes"] = int(row.get("comp_bytes", 0))
        if rec["error_code"] == 0 and int(row.get("exception_code", 0)) != 0:
            rec["error_code"] = int(row["exception_code"])

print(json.dumps({{"stages": stage_results, "records": all_records}}))
"""
        t_start = time.perf_counter()
        proc = sb.exec("python3", "-c", runner_script)
        stdout = proc.stdout.read()
        stderr = proc.stderr.read()
        exit_code = proc.wait()
        if exit_code != 0:
            raise RuntimeError(f"Contention replay failed (exit={exit_code}):\nSTDERR:\n{stderr}\nSTDOUT:\n{stdout}")
        data: dict[str, Any] = json.loads(stdout)
        data["sandbox_config"] = {
            "cpu": cpu,
            "memory_mb": memory_mb,
            "max_concurrent_queries": max_concurrent_queries,
            "max_memory_usage_bytes": max_memory_usage_bytes,
            "schema_variant": schema_variant,
            "replay_wall_s": round(time.perf_counter() - t_start, 2),
        }
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return data
    finally:
        sb.terminate()
