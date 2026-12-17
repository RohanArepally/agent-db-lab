"""Export consolidated ``traces.parquet`` and generate a single-file HTML Trace Viewer.

The HTML report is completely self-contained (inline CSS + JS, zero CDN or
server required) so you can open ``report.html`` directly in a browser and read
every turn, SQL query, ClickHouse ``system.query_log`` strip, and diagnostic
flag immediately after a Modal batch finishes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from agent_db_lab.models import RunTrace


def load_run_traces(results_dir: Path) -> list[RunTrace]:
    """Load all ``run_*.json`` files from ``results_dir`` sorted by ``run_id``."""
    traces: list[RunTrace] = []
    for path in sorted(results_dir.rglob("run_*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        traces.append(RunTrace.from_dict(payload))
    return traces


def export_traces_parquet(traces: list[RunTrace], parquet_path: Path) -> Path:
    """Flatten all queries across ``traces`` into a DuckDB-friendly ``traces.parquet``."""
    rows: list[dict[str, Any]] = []
    for trace in traces:
        for turn in trace.turns:
            for query in turn.queries:
                explain = query.telemetry.explain
                rows.append(
                    {
                        "run_id": trace.run_id,
                        "experiment_name": trace.experiment_name,
                        "incident_id": trace.incident_id,
                        "engine": trace.engine,
                        "schema_variant": trace.schema_variant,
                        "prompt_variant": trace.prompt_variant,
                        "model": trace.model,
                        "seed": trace.seed,
                        "ground_truth_service": trace.ground_truth_service,
                        "ground_truth_fault": trace.ground_truth_fault,
                        "mentioned_ground_truth_service": trace.mentioned_ground_truth_service,
                        "turn_idx": turn.turn_idx,
                        "is_parallel_turn": turn.is_parallel,
                        "llm_wall_ms": turn.llm_wall_ms,
                        "input_tokens": turn.input_tokens,
                        "cached_input_tokens": turn.cached_input_tokens,
                        "output_tokens": turn.output_tokens,
                        "query_id": query.query_id,
                        "call_idx_in_turn": query.call_idx_in_turn,
                        "batch_size": query.batch_size,
                        "sql": query.sql,
                        "db_wall_ms": query.db_wall_ms,
                        "query_duration_ms": query.telemetry.query_duration_ms,
                        "read_rows": query.telemetry.read_rows,
                        "read_bytes": query.telemetry.read_bytes,
                        "memory_usage_bytes": query.telemetry.memory_usage_bytes,
                        "rows_returned": query.rows_returned,
                        "rows_shown": query.rows_shown,
                        "truncated": query.truncated,
                        "error": query.error,
                        "target_table": query.target_table,
                        "query_intent": query.query_intent,
                        "text_predicate_style": query.text_predicate_style,
                        "primary_key_used": explain.primary_key_used if explain else False,
                        "secondary_indexes_used": ",".join(explain.secondary_indexes_used) if explain else "",
                        "selected_granules": explain.selected_granules if explain else None,
                        "total_granules": explain.total_granules if explain else None,
                        "granule_selectivity": query.granule_selectivity,
                        "scan_fraction": query.scan_fraction,
                        "projected_50tb_cold_scan_gb": query.projected_50tb_cold_scan_gb,
                        "unique_template_ratio": query.unique_template_ratio,
                        "window_overlap_prev": query.window_overlap_prev,
                        "flags": ",".join(query.flags),
                    }
                )

    parquet_path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        empty = pa.table({"run_id": pa.array([], type=pa.string())})
        pq.write_table(empty, parquet_path)
        return parquet_path

    table = pa.Table.from_pylist(rows)
    pq.write_table(table, parquet_path, compression="zstd")
    return parquet_path


def build_html_report(traces: list[RunTrace], output_html: Path) -> Path:
    """Build a self-contained single-file interactive HTML trace viewer."""
    serialized_runs = [trace.to_dict() for trace in traces]
    # Escape closing script tags so arbitrary log messages cannot break the inline script block
    embedded_json = json.dumps(serialized_runs).replace("</", "<\\/")

    html = _HTML_TEMPLATE.replace("__EMBEDDED_RUNS_JSON__", embedded_json)
    output_html.parent.mkdir(parents=True, exist_ok=True)
    output_html.write_text(html, encoding="utf-8")
    return output_html


_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>agent-db-lab Trace Viewer</title>
<style>
  :root {
    --bg: #0f1117;
    --panel: #171a23;
    --panel-alt: #1e2230;
    --border: #2a3042;
    --text: #e6e9f2;
    --muted: #9aa3b8;
    --accent: #6aa6ff;
    --green: #3ddc97;
    --yellow: #f7c948;
    --red: #ff6b6b;
    --purple: #b892ff;
    --orange: #ffa057;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: var(--sans); background: var(--bg); color: var(--text); line-height: 1.45; }
  header {
    padding: 16px 24px;
    border-bottom: 1px solid var(--border);
    background: var(--panel);
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  header h1 { margin: 0; font-size: 18px; font-weight: 600; }
  .subtitle { color: var(--muted); font-size: 13px; }
  .controls { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
  select, input[type="search"] {
    background: var(--panel-alt);
    border: 1px solid var(--border);
    color: var(--text);
    padding: 6px 10px;
    border-radius: 6px;
    font-size: 13px;
  }
  .container { padding: 20px 24px; max-width: 1500px; margin: 0 auto; }
  .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(185px, 1fr)); gap: 12px; margin-bottom: 18px; }
  .card { background: var(--panel); border: 1px solid var(--border); border-radius: 8px; padding: 12px 14px; }
  .card-label { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; }
  .card-value { font-size: 22px; font-weight: 600; margin-top: 4px; font-variant-numeric: tabular-nums; }
  .card-sub { color: var(--muted); font-size: 12px; margin-top: 2px; }
  .layout { display: grid; grid-template-columns: 470px 1fr; gap: 18px; align-items: start; }
  @media (max-width: 1100px) { .layout { grid-template-columns: 1fr; } }
  .panel { background: var(--panel); border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }
  .panel-header {
    padding: 10px 14px;
    background: var(--panel-alt);
    border-bottom: 1px solid var(--border);
    font-size: 13px;
    font-weight: 600;
    display: flex;
    justify-content: space-between;
    align-items: center;
  }
  .run-list { max-height: 76vh; overflow-y: auto; }
  .run-row {
    padding: 11px 14px;
    border-bottom: 1px solid var(--border);
    cursor: pointer;
    transition: background 0.12s;
  }
  .run-row:hover { background: #1d2231; }
  .run-row.active { background: #222a40; border-left: 3px solid var(--accent); }
  .run-title { display: flex; justify-content: space-between; gap: 8px; font-size: 13px; font-weight: 600; }
  .run-meta { color: var(--muted); font-size: 12px; margin-top: 4px; display: flex; flex-wrap: wrap; gap: 8px; }
  .bar-track { height: 6px; background: #262c3d; border-radius: 3px; overflow: hidden; margin-top: 7px; display: flex; }
  .bar-llm { background: var(--purple); }
  .bar-db { background: var(--green); }
  .detail-body { padding: 16px 18px; max-height: 76vh; overflow-y: auto; }
  .turn-card {
    border: 1px solid var(--border);
    border-radius: 8px;
    margin-bottom: 14px;
    background: #141720;
    overflow: hidden;
  }
  .turn-head {
    padding: 9px 12px;
    background: var(--panel-alt);
    border-bottom: 1px solid var(--border);
    font-size: 12px;
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    gap: 8px;
  }
  .turn-body { padding: 12px; }
  .assistant-note {
    font-size: 13px;
    color: #d6dcf0;
    background: #1a1f2d;
    border-left: 3px solid var(--purple);
    padding: 8px 10px;
    border-radius: 4px;
    margin-bottom: 10px;
    white-space: pre-wrap;
  }
  .query-box {
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 10px;
    margin-bottom: 10px;
    background: var(--bg);
  }
  .query-box:last-child { margin-bottom: 0; }
  .badges { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 8px; align-items: center; }
  .badge {
    font-size: 11px;
    font-weight: 600;
    padding: 2px 7px;
    border-radius: 999px;
    font-family: var(--mono);
  }
  .b-neutral { background: #252b3d; color: var(--text); }
  .b-red { background: rgba(255,107,107,0.18); color: var(--red); border: 1px solid rgba(255,107,107,0.4); }
  .b-yellow { background: rgba(247,201,72,0.16); color: var(--yellow); border: 1px solid rgba(247,201,72,0.4); }
  .b-green { background: rgba(61,220,151,0.16); color: var(--green); border: 1px solid rgba(61,220,151,0.4); }
  .b-purple { background: rgba(184,146,255,0.18); color: var(--purple); border: 1px solid rgba(184,146,255,0.4); }
  .b-orange { background: rgba(255,160,87,0.18); color: var(--orange); border: 1px solid rgba(255,160,87,0.4); }
  pre {
    margin: 6px 0;
    padding: 10px;
    background: #0b0d13;
    border: 1px solid #222738;
    border-radius: 6px;
    overflow-x: auto;
    font-family: var(--mono);
    font-size: 12px;
    white-space: pre-wrap;
    word-break: break-word;
  }
  .telemetry-strip {
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
    font-family: var(--mono);
    font-size: 11.5px;
    color: var(--muted);
    margin: 6px 0;
  }
  details { margin-top: 6px; }
  summary { cursor: pointer; font-size: 12px; color: var(--accent); user-select: none; }
  .final-box {
    background: #13201b;
    border: 1px solid rgba(61,220,151,0.35);
    border-radius: 8px;
    padding: 12px;
    margin-bottom: 14px;
    font-size: 13px;
    white-space: pre-wrap;
  }
</style>
</head>
<body>
<header>
  <div>
    <h1>agent-db-lab · Agent Query Trace Viewer</h1>
    <div class="subtitle">Inspect raw agent SQL, parallel fan-out, index hits, scan waste, and ClickHouse <code>system.query_log</code> telemetry.</div>
  </div>
  <div class="controls">
    <select id="variantFilter"><option value="ALL">All variants</option></select>
    <select id="modelFilter"><option value="ALL">All models</option></select>
    <select id="sortSelect">
      <option value="incident">Sort: Incident ID</option>
      <option value="bytes_desc">Sort: Bytes Scanned (high → low)</option>
      <option value="queries_desc">Sort: Query Count (high → low)</option>
      <option value="wall_desc">Sort: Wall Time (high → low)</option>
    </select>
    <input id="searchBox" type="search" placeholder="Search SQL / incident / service..." />
  </div>
</header>

<div class="container">
  <div class="cards" id="summaryCards"></div>
  <div class="layout">
    <div class="panel">
      <div class="panel-header">
        <span>Runs</span>
        <span id="runCount" class="subtitle"></span>
      </div>
      <div class="run-list" id="runList"></div>
    </div>
    <div class="panel">
      <div class="panel-header">
        <span id="detailTitle">Select a run to inspect</span>
        <span id="detailMeta" class="subtitle"></span>
      </div>
      <div class="detail-body" id="detailBody">
        <div class="subtitle">Click any run on the left to read its turn-by-turn SQL trajectory.</div>
      </div>
    </div>
  </div>
</div>

<script>
const RUNS = __EMBEDDED_RUNS_JSON__;
let selectedRunId = RUNS.length ? RUNS[0].run_id : null;

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtBytes(b) {
  if (!b) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0, val = b;
  while (val >= 1024 && i < units.length - 1) { val /= 1024; i++; }
  return `${val.toFixed(val >= 10 || i === 0 ? 0 : 2)} ${units[i]}`;
}

function fmtMs(ms) {
  if (ms == null) return "—";
  return ms >= 1000 ? `${(ms / 1000).toFixed(2)}s` : `${Math.round(ms)}ms`;
}

function runStats(run) {
  const queries = run.turns.flatMap(t => t.queries || []);
  const readBytes = queries.reduce((s, q) => s + (q.telemetry?.read_bytes || 0), 0);
  const zeroRows = queries.filter(q => (q.flags || []).includes("ZERO_ROWS")).length;
  const indexMisses = queries.filter(q => (q.flags || []).includes("INDEX_MISS")).length;
  const fullScans = queries.filter(q => (q.flags || []).includes("FULL_SCAN")).length;
  const rescans = queries.filter(q => (q.flags || []).includes("RE_SCAN")).length;
  const parallelTurns = run.turns.filter(t => t.is_parallel).length;
  const tokensIn = run.turns.reduce((s, t) => s + (t.input_tokens || 0), 0);
  const tokensCached = run.turns.reduce((s, t) => s + (t.cached_input_tokens || 0), 0);
  const tokensOut = run.turns.reduce((s, t) => s + (t.output_tokens || 0), 0);
  return { queries, readBytes, zeroRows, indexMisses, fullScans, rescans, parallelTurns, tokensIn, tokensCached, tokensOut };
}

function badgeClass(flag) {
  if (["INDEX_MISS", "FULL_SCAN", "SQL_ERROR"].includes(flag)) return "b-red";
  if (["ZERO_ROWS", "DUPE_FLOOD", "RE_SCAN"].includes(flag)) return "b-yellow";
  if (flag === "PARALLEL") return "b-purple";
  if (flag === "LIKE_RESCUED") return "b-orange";
  return "b-neutral";
}

function populateFilters() {
  const variants = [...new Set(RUNS.map(r => `${r.schema_variant}/${r.prompt_variant}`))].sort();
  const models = [...new Set(RUNS.map(r => r.model))].sort();
  const vf = document.getElementById("variantFilter");
  const mf = document.getElementById("modelFilter");
  variants.forEach(v => { const o = document.createElement("option"); o.value = v; o.textContent = v; vf.appendChild(o); });
  models.forEach(m => { const o = document.createElement("option"); o.value = m; o.textContent = m; mf.appendChild(o); });
}

function filteredRuns() {
  const vf = document.getElementById("variantFilter").value;
  const mf = document.getElementById("modelFilter").value;
  const sort = document.getElementById("sortSelect").value;
  const q = document.getElementById("searchBox").value.trim().toLowerCase();

  let list = RUNS.filter(r => {
    if (vf !== "ALL" && `${r.schema_variant}/${r.prompt_variant}` !== vf) return false;
    if (mf !== "ALL" && r.model !== mf) return false;
    if (q) {
      const hay = [r.run_id, r.incident_id, r.ground_truth_service, r.ground_truth_fault,
        ...r.turns.flatMap(t => (t.queries || []).map(x => x.sql))].join(" ").toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  list.sort((a, b) => {
    const sa = runStats(a), sb = runStats(b);
    if (sort === "bytes_desc") return sb.readBytes - sa.readBytes;
    if (sort === "queries_desc") return sb.queries.length - sa.queries.length;
    if (sort === "wall_desc") return b.total_wall_ms - a.total_wall_ms;
    return a.incident_id.localeCompare(b.incident_id) || a.run_id.localeCompare(b.run_id);
  });
  return list;
}

function renderSummary(runs) {
  const allQueries = runs.flatMap(r => r.turns.flatMap(t => t.queries || []));
  const totalBytes = allQueries.reduce((s, q) => s + (q.telemetry?.read_bytes || 0), 0);
  const totalLlm = runs.reduce((s, r) => s + (r.total_llm_ms || 0), 0);
  const totalDb = runs.reduce((s, r) => s + (r.total_db_ms || 0), 0);
  const parallelTurns = runs.reduce((s, r) => s + r.turns.filter(t => t.is_parallel).length, 0);
  const toolTurns = runs.reduce((s, r) => s + r.turns.filter(t => (t.queries || []).length > 0).length, 0);
  const rescans = allQueries.filter(q => q.window_overlap_prev).length;
  const indexMiss = allQueries.filter(q => (q.flags || []).includes("INDEX_MISS")).length;
  const likeRescued = allQueries.filter(q => (q.flags || []).includes("LIKE_RESCUED")).length;
  const explicitToken = allQueries.filter(q => q.text_predicate_style === "explicit_token_fn").length;
  const dbShare = (totalLlm + totalDb) > 0 ? ((totalDb / (totalLlm + totalDb)) * 100).toFixed(1) : "0.0";

  const cards = [
    { label: "Runs / Queries", value: `${runs.length} / ${allQueries.length}`, sub: `${(allQueries.length / Math.max(runs.length, 1)).toFixed(1)} queries/run` },
    { label: "DB Share of Wall Time", value: `${dbShare}%`, sub: `DB ${fmtMs(totalDb)} · LLM ${fmtMs(totalLlm)}` },
    { label: "Total Bytes Read", value: fmtBytes(totalBytes), sub: `${fmtBytes(totalBytes / Math.max(runs.length, 1))}/run` },
    { label: "Parallel Tool Turns", value: `${parallelTurns} / ${toolTurns}`, sub: `${((parallelTurns / Math.max(toolTurns, 1)) * 100).toFixed(0)}% of query turns` },
    { label: "Turn Window Re-Scans", value: `${rescans}`, sub: `${((rescans / Math.max(allQueries.length, 1)) * 100).toFixed(0)}% overlap prev turn` },
    { label: "Text Search / Index", value: `${indexMiss} misses`, sub: `${explicitToken} hasToken · ${likeRescued} ILIKE rescued` },
  ];
  document.getElementById("summaryCards").innerHTML = cards.map(c =>
    `<div class="card"><div class="card-label">${esc(c.label)}</div><div class="card-value">${esc(c.value)}</div><div class="card-sub">${esc(c.sub)}</div></div>`
  ).join("");
}

function renderRunList(runs) {
  document.getElementById("runCount").textContent = `${runs.length} shown`;
  const listEl = document.getElementById("runList");
  listEl.innerHTML = runs.map(run => {
    const s = runStats(run);
    const total = Math.max(run.total_llm_ms + run.total_db_ms, 1);
    const llmPct = (run.total_llm_ms / total) * 100;
    const dbPct = (run.total_db_ms / total) * 100;
    const active = run.run_id === selectedRunId ? "active" : "";
    const hitBadge = run.mentioned_ground_truth_service
      ? `<span class="badge b-green">service named</span>`
      : `<span class="badge b-neutral">check manually</span>`;
    return `
      <div class="run-row ${active}" data-id="${esc(run.run_id)}">
        <div class="run-title">
          <span>${esc(run.incident_id)} · ${esc(run.schema_variant)}/${esc(run.prompt_variant)}</span>
          ${hitBadge}
        </div>
        <div class="run-meta">
          <span>GT: <b>${esc(run.ground_truth_service)}</b> (${esc(run.ground_truth_fault)})</span>
          <span>${s.queries.length} queries (${s.parallelTurns} par)</span>
          <span>${fmtBytes(s.readBytes)}</span>
          <span>${fmtMs(run.total_wall_ms)}</span>
        </div>
        <div class="bar-track" title="Purple = LLM think time, Green = DB wait time">
          <div class="bar-llm" style="width:${llmPct}%"></div>
          <div class="bar-db" style="width:${dbPct}%"></div>
        </div>
      </div>`;
  }).join("");

  listEl.querySelectorAll(".run-row").forEach(el => {
    el.addEventListener("click", () => {
      selectedRunId = el.getAttribute("data-id");
      render();
    });
  });
}

function renderDetail(run) {
  const titleEl = document.getElementById("detailTitle");
  const metaEl = document.getElementById("detailMeta");
  const bodyEl = document.getElementById("detailBody");

  if (!run) {
    titleEl.textContent = "No matching runs";
    metaEl.textContent = "";
    bodyEl.innerHTML = `<div class="subtitle">Adjust filters to inspect a run.</div>`;
    return;
  }

  const s = runStats(run);
  titleEl.textContent = `${run.incident_id} · ${run.engine} (${run.schema_variant} / ${run.prompt_variant}) · ${run.model}`;
  metaEl.textContent = `Alert: ${run.alert_time_utc} UTC · Tokens: ${s.tokensIn.toLocaleString()} in (${s.tokensCached.toLocaleString()} cached) / ${s.tokensOut.toLocaleString()} out`;

  const finalHtml = `
    <div class="final-box">
      <div style="margin-bottom:6px;font-weight:600;color:var(--green)">
        Ground Truth: ${esc(run.ground_truth_service)} (${esc(run.ground_truth_fault)}) · Final Agent Diagnosis
      </div>
      <div>${esc(run.final_response)}</div>
    </div>`;

  const turnsHtml = run.turns.map(turn => {
    const parallelPill = turn.is_parallel
      ? `<span class="badge b-purple">PARALLEL ×${turn.queries.length}</span>`
      : (turn.queries.length ? `<span class="badge b-neutral">SYNC ×1</span>` : `<span class="badge b-green">FINAL</span>`);

    const assistantHtml = turn.assistant_text
      ? `<div class="assistant-note">${esc(turn.assistant_text)}</div>`
      : "";

    const queriesHtml = (turn.queries || []).map(q => {
      const ex = q.telemetry?.explain;
      const flags = (q.flags || []).map(f => `<span class="badge ${badgeClass(f)}">${esc(f)}</span>`).join("");
      const gran = (ex && ex.selected_granules != null && ex.total_granules != null)
        ? `${ex.selected_granules}/${ex.total_granules} granules (${(q.granule_selectivity * 100).toFixed(1)}%)`
        : "granules n/a";
      const secIdx = (ex && ex.secondary_indexes_used && ex.secondary_indexes_used.length)
        ? ex.secondary_indexes_used.join(", ")
        : "none";
      const proj = q.projected_50tb_cold_scan_gb != null ? `${q.projected_50tb_cold_scan_gb} GB @50TB` : "—";
      const uniq = q.unique_template_ratio != null
        ? `${q.unique_template_count} uniq (${Math.round(q.unique_template_ratio * 100)}%)`
        : "—";

      return `
        <div class="query-box">
          <div class="badges">
            <span class="badge b-neutral">${esc(q.query_intent)}</span>
            <span class="badge b-neutral">table:${esc(q.target_table || "?")}</span>
            ${q.text_predicate_style !== "none" ? `<span class="badge b-neutral">text:${esc(q.text_predicate_style)}</span>` : ""}
            ${flags}
          </div>
          <pre>${esc(q.sql)}</pre>
          <div class="telemetry-strip">
            <span>db: <b>${fmtMs(q.db_wall_ms)}</b></span>
            <span>read: <b>${fmtBytes(q.telemetry?.read_bytes || 0)}</b> (${(q.telemetry?.read_rows || 0).toLocaleString()} rows)</span>
            <span>${esc(gran)}</span>
            <span>pk: <b>${ex ? (ex.primary_key_used ? "YES" : "NO") : "?"}</b> · skip_idx: <b>${esc(secIdx)}</b></span>
            <span>returned: <b>${q.rows_returned}</b> (shown ${q.rows_shown})</span>
            <span>templates: <b>${esc(uniq)}</b></span>
            <span>proj: <b>${esc(proj)}</b></span>
          </div>
          ${ex && ex.raw_explain ? `<details><summary>EXPLAIN indexes = 1</summary><pre>${esc(ex.raw_explain)}</pre></details>` : ""}
          <details><summary>Result preview (${q.rows_shown} rows${q.truncated ? ", truncated" : ""})</summary><pre>${esc(q.result_preview)}</pre></details>
        </div>`;
    }).join("");

    return `
      <div class="turn-card">
        <div class="turn-head">
          <div><b>Turn ${turn.turn_idx}</b> ${parallelPill}</div>
          <div class="subtitle">LLM: ${fmtMs(turn.llm_wall_ms)} · DB batch: ${fmtMs(turn.db_batch_wall_ms)} · Tokens: ${turn.input_tokens.toLocaleString()} in (${turn.cached_input_tokens.toLocaleString()} cached) / ${turn.output_tokens.toLocaleString()} out</div>
        </div>
        <div class="turn-body">${assistantHtml}${queriesHtml}</div>
      </div>`;
  }).join("");

  bodyEl.innerHTML = finalHtml + turnsHtml;
}

function render() {
  const runs = filteredRuns();
  renderSummary(runs);
  if (runs.length && !runs.some(r => r.run_id === selectedRunId)) {
    selectedRunId = runs[0].run_id;
  }
  renderRunList(runs);
  const activeRun = runs.find(r => r.run_id === selectedRunId) || null;
  renderDetail(activeRun);
}

populateFilters();
["variantFilter", "modelFilter", "sortSelect", "searchBox"].forEach(id => {
  document.getElementById(id).addEventListener("input", render);
});
render();
</script>
</body>
</html>
"""
