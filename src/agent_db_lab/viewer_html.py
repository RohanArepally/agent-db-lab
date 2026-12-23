"""HTML/CSS/JS frontend template for the agent-db-lab trace viewer.

Supports two identical rendering modes from one zero-dependency template:
- Hosted static site mode (GitHub Pages): fetches ``./data/manifest.json`` on
  load and lazy-fetches individual run JSON files on demand.
- Standalone single-file mode (``report.html``): reads an inline
  ``__EMBEDDED_BUNDLE_JSON__`` object with zero network requests.
"""

from __future__ import annotations

VIEWER_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>agent-db-lab · ClickHouse SRE Agent Trace Viewer</title>
<link rel="preconnect" href="https://fonts.googleapis.com" />
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:ital,wght@0,400;0,500;0,600;1,400&family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet" />
<style>
  :root {
    --bg: #ffffff;
    --bg-subtle: #f7f7f6;
    --bg-elevated: #ffffff;
    --bg-hover: #f2f2f0;
    --bg-active: #eef4fa;
    --border: rgba(0, 0, 0, 0.09);
    --border-strong: rgba(0, 0, 0, 0.18);
    --text: #1f2328;
    --text-muted: #57606a;
    --text-faint: #6e7781;
    --accent: #2b5b84;
    --accent-soft: rgba(43, 91, 132, 0.10);

    --pass-bg: #eef7f1;
    --pass-border: rgba(47, 111, 78, 0.28);
    --pass-text: #1d5c3b;

    --fail-bg: #fdf2f2;
    --fail-border: rgba(185, 28, 28, 0.24);
    --fail-text: #991b1b;

    --warn-bg: #fcf8eb;
    --warn-border: rgba(161, 114, 24, 0.30);
    --warn-text: #855500;

    --prim-bg: #f3f1fb;
    --prim-border: rgba(84, 66, 164, 0.25);
    --prim-text: #493892;

    --info-bg: #f0f6fb;
    --info-border: rgba(43, 91, 132, 0.22);
    --info-text: #255075;

    --sql-kw: #5442a4;
    --sql-fn: #2b5b84;
    --sql-str: #2f6f4e;
    --sql-num: #8c4327;
    --sql-cmt: #6b7280;
    --sql-op: #57606a;

    --sans: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    --mono: "IBM Plex Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --radius: 8px;
  }

  [data-theme="dark"] {
    --bg: #0f1117;
    --bg-subtle: #161922;
    --bg-elevated: #141720;
    --bg-hover: #1d2230;
    --bg-active: #1e283b;
    --border: rgba(255, 255, 255, 0.09);
    --border-strong: rgba(255, 255, 255, 0.18);
    --text: #e6e9f2;
    --text-muted: #9aa3b8;
    --text-faint: #778097;
    --accent: #7ab3ff;
    --accent-soft: rgba(122, 179, 255, 0.14);

    --pass-bg: rgba(46, 160, 99, 0.13);
    --pass-border: rgba(61, 220, 151, 0.32);
    --pass-text: #56df9f;

    --fail-bg: rgba(248, 81, 73, 0.13);
    --fail-border: rgba(255, 107, 107, 0.34);
    --fail-text: #ff8585;

    --warn-bg: rgba(210, 153, 34, 0.14);
    --warn-border: rgba(247, 201, 72, 0.34);
    --warn-text: #f3c85c;

    --prim-bg: rgba(163, 130, 255, 0.14);
    --prim-border: rgba(184, 146, 255, 0.34);
    --prim-text: #c6abff;

    --info-bg: rgba(106, 166, 255, 0.12);
    --info-border: rgba(106, 166, 255, 0.30);
    --info-text: #8ec0ff;

    --sql-kw: #c0a4ff;
    --sql-fn: #7cb7ff;
    --sql-str: #7ee2a8;
    --sql-num: #f4a471;
    --sql-cmt: #8b95ab;
    --sql-op: #a5b0c7;
  }

  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; background: var(--bg); color: var(--text); font-family: var(--sans); line-height: 1.5; -webkit-font-smoothing: antialiased; }
  a { color: var(--accent); text-decoration: none; }
  a:hover { text-decoration: underline; }

  .topbar {
    position: sticky;
    top: 0;
    z-index: 20;
    background: color-mix(in srgb, var(--bg) 92%, transparent);
    backdrop-filter: blur(12px);
    border-bottom: 1px solid var(--border);
  }
  .topbar-inner {
    max-width: 1440px;
    margin: 0 auto;
    padding: 12px 24px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  .brand { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }
  .brand h1 { margin: 0; font-size: 16px; font-weight: 600; letter-spacing: -0.02em; }
  .brand-sub { color: var(--text-muted); font-size: 13px; }
  .top-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }

  .btn {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 5px 10px;
    border-radius: 6px;
    border: 1px solid var(--border-strong);
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    font-size: 12.5px;
    font-weight: 500;
    cursor: pointer;
    transition: background 0.12s, border-color 0.12s;
  }
  .btn:hover { background: var(--bg-hover); text-decoration: none; }
  .btn-subtle { border-color: var(--border); background: var(--bg-subtle); color: var(--text-muted); }
  .btn-subtle:hover { color: var(--text); background: var(--bg-hover); }
  .btn-accent { border-color: var(--info-border); background: var(--info-bg); color: var(--info-text); }

  .page { max-width: 1440px; margin: 0 auto; padding: 18px 24px 48px; }

  /* Scorecard section */
  .scorecard-wrap {
    margin-bottom: 18px;
    border: 1px solid var(--border);
    border-radius: var(--radius);
    background: var(--bg-elevated);
    overflow: hidden;
  }
  .scorecard-head {
    padding: 10px 14px;
    background: var(--bg-subtle);
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
  }
  .scorecard-title { font-size: 13px; font-weight: 600; display: flex; align-items: center; gap: 8px; }
  .scorecard-body { overflow-x: auto; }
  .scorecard-body.collapsed { display: none; }

  table.score-table {
    width: 100%;
    border-collapse: collapse;
    font-size: 12px;
    font-variant-numeric: tabular-nums;
  }
  table.score-table th {
    text-align: left;
    padding: 7px 8px;
    font-size: 10.5px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.03em;
    color: var(--text-muted);
    border-bottom: 1px solid var(--border);
    white-space: nowrap;
  }
  table.score-table th.num, table.score-table td.num { text-align: right; }
  table.score-table td {
    padding: 7px 8px;
    border-bottom: 1px solid var(--border);
    white-space: nowrap;
  }
  table.score-table tbody tr { cursor: pointer; transition: background 0.1s; }
  table.score-table tbody tr:last-child td { border-bottom: none; }
  table.score-table tbody tr:hover { background: var(--bg-hover); }
  table.score-table tbody tr.selected-exp { background: var(--bg-active); }
  .exp-code { font-family: var(--mono); font-size: 11.5px; font-weight: 600; }
  .exp-desc { color: var(--text-muted); font-size: 11px; display: block; margin-top: 1px; }
  .best-val { font-weight: 600; color: var(--pass-text); }

  /* Workspace layout */
  .workspace {
    display: grid;
    grid-template-columns: 312px minmax(0, 1fr);
    gap: 20px;
    align-items: start;
  }
  @media (max-width: 980px) {
    .workspace { grid-template-columns: 1fr; }
    .sidebar { position: static !important; max-height: none !important; }
  }

  /* Sidebar */
  .sidebar {
    position: sticky;
    top: 66px;
    border: 1px solid var(--border);
    border-radius: var(--radius);
    background: var(--bg-elevated);
    display: flex;
    flex-direction: column;
    max-height: calc(100vh - 88px);
    overflow: hidden;
  }
  .sidebar-controls {
    padding: 10px 12px;
    background: var(--bg-subtle);
    border-bottom: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .seg-tabs {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 4px;
    background: var(--border);
    padding: 2px;
    border-radius: 6px;
  }
  .seg-tab {
    border: none;
    background: transparent;
    color: var(--text-muted);
    font-family: var(--sans);
    font-size: 12px;
    font-weight: 500;
    padding: 5px 8px;
    border-radius: 4px;
    cursor: pointer;
  }
  .seg-tab.active {
    background: var(--bg);
    color: var(--text);
    box-shadow: 0 1px 2px rgba(0,0,0,0.08);
  }
  .filter-row { display: flex; gap: 6px; }
  .sidebar input[type="search"], .sidebar select {
    width: 100%;
    padding: 6px 8px;
    border-radius: 6px;
    border: 1px solid var(--border-strong);
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    font-size: 12.5px;
    min-width: 0;
  }
  .list-count {
    padding: 6px 12px;
    font-size: 11.5px;
    color: var(--text-faint);
    border-bottom: 1px solid var(--border);
    display: flex;
    justify-content: space-between;
  }
  .sidebar-list { overflow-y: auto; flex: 1; }

  .inc-row, .run-row {
    padding: 10px 12px;
    border-bottom: 1px solid var(--border);
    cursor: pointer;
    transition: background 0.1s;
    border-left: 3px solid transparent;
  }
  .inc-row:hover, .run-row:hover { background: var(--bg-hover); }
  .inc-row.active, .run-row.active { background: var(--bg-active); border-left-color: var(--accent); }
  .row-top { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 13px; font-weight: 600; }
  .row-sub { color: var(--text-muted); font-size: 12px; margin-top: 2px; display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  .inc-matrix { display: flex; gap: 6px; margin-top: 6px; flex-wrap: wrap; }
  .mini-exp {
    font-family: var(--mono);
    font-size: 10.5px;
    padding: 1px 6px;
    border-radius: 4px;
    border: 1px solid var(--border);
    background: var(--bg-subtle);
    color: var(--text-muted);
  }
  .mini-exp.all-pass { background: var(--pass-bg); border-color: var(--pass-border); color: var(--pass-text); }
  .mini-exp.all-fail { background: var(--fail-bg); border-color: var(--fail-border); color: var(--fail-text); }
  .mini-exp.mixed { background: var(--warn-bg); border-color: var(--warn-border); color: var(--warn-text); }

  /* Main trace pane */
  .trace-pane { min-width: 0; max-width: 960px; }
  .trace-header {
    padding: 18px 20px;
    border: 1px solid var(--border);
    border-radius: var(--radius);
    background: var(--bg-elevated);
    margin-bottom: 18px;
  }
  .trace-header-top {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 12px;
    flex-wrap: wrap;
  }
  .trace-title { margin: 0; font-size: 18px; font-weight: 600; letter-spacing: -0.02em; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .trace-gt { color: var(--text-muted); font-size: 13px; margin-top: 4px; }
  .trace-gt code { font-family: var(--mono); font-size: 12px; background: var(--bg-subtle); padding: 1px 5px; border-radius: 4px; border: 1px solid var(--border); color: var(--text); }

  /* Cross-experiment switcher on the current incident */
  .compare-bar {
    margin-top: 14px;
    padding-top: 12px;
    border-top: 1px solid var(--border);
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
    justify-content: space-between;
  }
  .setup-pills, .seed-pills { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
  .setup-pill, .seed-pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px 10px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--bg-subtle);
    color: var(--text-muted);
    font-family: var(--mono);
    font-size: 12px;
    cursor: pointer;
    transition: all 0.12s;
  }
  .setup-pill:hover, .seed-pill:hover { background: var(--bg-hover); color: var(--text); }
  .setup-pill.active, .seed-pill.active {
    background: var(--bg-active);
    border-color: var(--accent);
    color: var(--text);
    font-weight: 600;
  }
  .dot { width: 7px; height: 7px; border-radius: 50%; display: inline-block; }
  .dot-pass { background: #2f855a; }
  .dot-fail { background: #dc2626; }
  .dot-mixed { background: #d97706; }

  .run-summary-strip {
    margin-top: 12px;
    display: flex;
    flex-wrap: wrap;
    gap: 6px 12px;
    font-size: 12.5px;
    color: var(--text-muted);
    font-variant-numeric: tabular-nums;
  }
  .run-summary-strip b { color: var(--text); font-weight: 600; }

  /* Badges / pills */
  .pill {
    display: inline-flex;
    align-items: center;
    font-family: var(--mono);
    font-size: 11px;
    font-weight: 600;
    padding: 2px 7px;
    border-radius: 999px;
    border: 1px solid transparent;
    line-height: 1.35;
  }
  .pill-pass { background: var(--pass-bg); border-color: var(--pass-border); color: var(--pass-text); }
  .pill-fail { background: var(--fail-bg); border-color: var(--fail-border); color: var(--fail-text); }
  .pill-warn { background: var(--warn-bg); border-color: var(--warn-border); color: var(--warn-text); }
  .pill-prim { background: var(--prim-bg); border-color: var(--prim-border); color: var(--prim-text); }
  .pill-info { background: var(--info-bg); border-color: var(--info-border); color: var(--info-text); }
  .pill-neutral { background: var(--bg-subtle); border-color: var(--border); color: var(--text-muted); }

  /* Turn narrative blocks (Appendix style) */
  .turn-section { margin-bottom: 24px; }
  .turn-heading {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    margin: 0 0 10px 0;
    padding-bottom: 6px;
    border-bottom: 1px solid var(--border);
  }
  .turn-heading-main {
    font-size: 15px;
    font-weight: 600;
    letter-spacing: -0.015em;
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  .turn-timing {
    font-family: var(--mono);
    font-size: 12px;
    font-weight: 400;
    color: var(--text-muted);
  }

  /* Compact 1-line MCP metadata call */
  .mcp-line {
    padding: 9px 13px;
    border-radius: var(--radius);
    background: var(--bg-subtle);
    border: 1px solid var(--border);
    font-family: var(--mono);
    font-size: 12.5px;
    margin-bottom: 10px;
  }
  .mcp-line-head {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
  }
  .mcp-call-name { color: var(--sql-fn); font-weight: 500; }
  .mcp-arrow { color: var(--text-faint); margin: 0 6px; }
  .mcp-result-inline { color: var(--text); }
  .mcp-meta { color: var(--text-muted); font-size: 11.5px; }
  .mcp-tables-list {
    margin-top: 5px;
    color: var(--text-muted);
    font-size: 12px;
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }
  .table-chip {
    display: inline-flex;
    align-items: baseline;
    gap: 4px;
    padding: 1px 7px;
    border-radius: 4px;
    background: var(--bg);
    border: 1px solid var(--border);
    color: var(--text);
    font-size: 11.5px;
  }
  .table-chip span { color: var(--text-faint); font-size: 10.5px; }

  /* Query block (Appendix-style SQL card) */
  .query-card {
    border: 1px solid var(--border);
    border-radius: var(--radius);
    background: var(--bg-subtle);
    margin-bottom: 12px;
    overflow: hidden;
  }
  .query-card.has-error { border-color: var(--fail-border); }
  .query-card-head {
    padding: 7px 12px;
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    flex-wrap: wrap;
    font-size: 12px;
  }
  .query-caption {
    font-family: var(--mono);
    color: var(--sql-cmt);
    font-size: 12px;
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
  }
  .query-caption strong { color: var(--text); font-weight: 600; font-style: normal; }
  .query-head-right { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }

  .sql-code {
    margin: 0;
    padding: 12px 14px;
    font-family: var(--mono);
    font-size: 12.5px;
    line-height: 1.58;
    overflow-x: auto;
    white-space: pre;
    color: var(--text);
    background: transparent;
  }
  .sql-kw { color: var(--sql-kw); font-weight: 500; }
  .sql-fn { color: var(--sql-fn); }
  .sql-str { color: var(--sql-str); }
  .sql-num { color: var(--sql-num); }
  .sql-cmt { color: var(--sql-cmt); font-style: italic; }

  /* Result footer directly beneath SQL (mirrors `-- => ...`) */
  .query-result-bar {
    padding: 8px 14px;
    border-top: 1px dashed var(--border);
    background: color-mix(in srgb, var(--bg) 60%, var(--bg-subtle));
    font-family: var(--mono);
    font-size: 12px;
  }
  .result-metrics {
    color: var(--text-muted);
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
  }
  .result-metrics .arrow { color: var(--sql-cmt); font-weight: 600; }
  .result-metrics b { color: var(--text); font-weight: 500; }
  .error-banner {
    margin-top: 6px;
    padding: 8px 10px;
    border-radius: 6px;
    background: var(--fail-bg);
    border: 1px solid var(--fail-border);
    color: var(--fail-text);
    font-family: var(--mono);
    font-size: 12px;
    white-space: pre-wrap;
    word-break: break-word;
  }

  /* Inline preview table (top ~4 rows) */
  .preview-inline {
    margin-top: 8px;
    overflow-x: auto;
  }
  .preview-headline {
    font-size: 11.5px;
    color: var(--text-muted);
    margin-bottom: 5px;
  }
  table.mini-table {
    width: 100%;
    border-collapse: collapse;
    font-family: var(--mono);
    font-size: 11.5px;
    line-height: 1.4;
  }
  table.mini-table th {
    text-align: left;
    padding: 3px 8px 4px 0;
    color: var(--text-faint);
    font-weight: 500;
    border-bottom: 1px solid var(--border);
    white-space: nowrap;
  }
  table.mini-table td {
    padding: 3px 8px 3px 0;
    color: var(--text);
    border-bottom: 1px solid color-mix(in srgb, var(--border) 60%, transparent);
    max-width: 440px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  table.mini-table tr:last-child td { border-bottom: none; }
  table.mini-table td.num, table.mini-table th.num { text-align: right; }

  .disclosure-row {
    margin-top: 8px;
    display: flex;
    flex-wrap: wrap;
    gap: 14px;
    align-items: flex-start;
  }
  details.sub-detail { width: 100%; margin-top: 4px; }
  details.sub-detail > summary {
    cursor: pointer;
    font-family: var(--sans);
    font-size: 12px;
    color: var(--accent);
    user-select: none;
    list-style: none;
    display: inline-flex;
    align-items: center;
    gap: 5px;
  }
  details.sub-detail > summary::-webkit-details-marker { display: none; }
  details.sub-detail > summary::before { content: "▸"; font-size: 10px; transition: transform 0.12s; }
  details.sub-detail[open] > summary::before { transform: rotate(90deg); }
  details.sub-detail pre.raw-pre {
    margin: 8px 0 2px;
    padding: 10px 12px;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 6px;
    font-family: var(--mono);
    font-size: 11.5px;
    line-height: 1.48;
    overflow-x: auto;
    white-space: pre-wrap;
    word-break: break-word;
    max-height: 360px;
    overflow-y: auto;
    color: var(--text);
  }
  .telemetry-grid {
    margin-top: 8px;
    display: flex;
    flex-wrap: wrap;
    gap: 8px 16px;
    font-family: var(--mono);
    font-size: 11.5px;
    color: var(--text-muted);
    padding: 8px 10px;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 6px;
  }
  .telemetry-grid b { color: var(--text); font-weight: 500; }

  /* Reasoning disclosure */
  details.reasoning-box {
    margin-bottom: 10px;
    padding: 7px 11px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--bg-subtle);
    font-size: 12.5px;
  }
  details.reasoning-box > summary { cursor: pointer; color: var(--text-muted); font-weight: 500; }
  .reasoning-body { margin-top: 8px; color: var(--text-muted); white-space: pre-wrap; font-size: 12.5px; line-height: 1.5; }

  /* Final diagnosis box */
  .diagnosis-card {
    padding: 16px 18px;
    border-radius: var(--radius);
    border: 1px solid var(--pass-border);
    background: var(--pass-bg);
    font-size: 14px;
    line-height: 1.6;
  }
  .diagnosis-card.is-fail {
    border-color: var(--fail-border);
    background: var(--fail-bg);
  }
  .diagnosis-card p { margin: 0 0 10px 0; }
  .diagnosis-card p:last-child { margin-bottom: 0; }
  .diagnosis-card ul { margin: 6px 0 10px 0; padding-left: 20px; }
  .diagnosis-card li { margin: 4px 0; }
  .diagnosis-card code {
    font-family: var(--mono);
    font-size: 0.86em;
    padding: 1px 5px;
    border-radius: 4px;
    background: color-mix(in srgb, var(--bg) 72%, transparent);
    border: 1px solid var(--border);
  }
  .diagnosis-verdict-foot {
    margin-top: 12px;
    padding-top: 10px;
    border-top: 1px solid var(--border);
    font-size: 12px;
    color: var(--text-muted);
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
    align-items: center;
  }

  .copy-btn {
    border: none;
    background: transparent;
    color: var(--text-faint);
    font-family: var(--sans);
    font-size: 11px;
    cursor: pointer;
    padding: 2px 6px;
    border-radius: 4px;
  }
  .copy-btn:hover { background: var(--bg-hover); color: var(--text); }

  .loading-state, .empty-state {
    padding: 40px 20px;
    text-align: center;
    color: var(--text-muted);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    background: var(--bg-subtle);
    font-size: 14px;
  }
</style>
</head>
<body>
<header class="topbar">
  <div class="topbar-inner">
    <div class="brand">
      <h1>agent-db-lab</h1>
      <span class="brand-sub" id="brandSubtitle">ClickHouse SRE Agent Trace Viewer</span>
    </div>
    <div class="top-actions">
      <button class="btn btn-accent" id="featuredBtn" style="display:none">Blog Appendix Trace (inc_048)</button>
      <a class="btn btn-subtle" id="repoLink" href="https://github.com/RohanArepally/agent-db-lab" target="_blank" rel="noopener">GitHub Repo</a>
      <button class="btn btn-subtle" id="themeToggle" title="Toggle light/dark theme">Dark mode</button>
    </div>
  </div>
</header>

<main class="page">
  <section class="scorecard-wrap" id="scorecardSection" style="display:none">
    <div class="scorecard-head">
      <div class="scorecard-title">
        <span>Experiment Scorecard</span>
        <span class="brand-sub" id="scorecardMeta"></span>
      </div>
      <div style="display:flex;gap:8px;align-items:center">
        <button class="btn btn-subtle" id="clearExpFilter" style="display:none">Show all setups</button>
        <button class="btn btn-subtle" id="toggleScorecard">Hide</button>
      </div>
    </div>
    <div class="scorecard-body" id="scorecardBody"></div>
  </section>

  <div class="workspace">
    <aside class="sidebar">
      <div class="sidebar-controls">
        <div class="seg-tabs" id="viewModeTabs">
          <button class="seg-tab active" data-mode="incidents">By Incident</button>
          <button class="seg-tab" data-mode="runs">All Runs</button>
        </div>
        <input id="searchBox" type="search" placeholder="Search incident, service, fault..." />
        <div class="filter-row" id="runFiltersRow" style="display:none">
          <select id="setupFilter"><option value="ALL">All setups</option></select>
          <select id="outcomeFilter">
            <option value="ALL">All results</option>
            <option value="PASS">PASS only</option>
            <option value="FAIL">FAIL only</option>
          </select>
        </div>
        <div class="filter-row" id="sortRow" style="display:none">
          <select id="sortSelect">
            <option value="incident">Sort: Incident</option>
            <option value="turns_desc">Sort: Most turns</option>
            <option value="rows_desc">Sort: Rows scanned</option>
            <option value="wall_desc">Sort: Wall time</option>
            <option value="cost_desc">Sort: LLM cost</option>
          </select>
        </div>
      </div>
      <div class="list-count">
        <span id="listCountLabel">Loading...</span>
        <span id="listHint">j / k to navigate</span>
      </div>
      <div class="sidebar-list" id="sidebarList"></div>
    </aside>

    <section class="trace-pane" id="tracePane">
      <div class="loading-state">Loading experiment traces...</div>
    </section>
  </div>
</main>

<script>
const EMBEDDED_BUNDLE = __EMBEDDED_BUNDLE_JSON__;

const state = {
  manifest: null,
  runCache: new Map(),
  viewMode: "incidents", // "incidents" | "runs"
  selectedSetupFilter: "ALL",
  selectedOutcomeFilter: "ALL",
  sortBy: "incident",
  search: "",
  selectedRunId: null,
  scorecardOpen: true,
};

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtMs(ms) {
  if (ms == null || Number.isNaN(ms)) return "—";
  if (ms >= 1000) return `${(ms / 1000).toFixed(ms >= 10000 ? 1 : 2)}s`;
  return `${Math.round(ms)}ms`;
}

function fmtSecShort(ms) {
  if (ms == null) return "—";
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`;
}

function fmtCount(n) {
  if (n == null) return "0";
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 10_000) return `${Math.round(n / 1000)}k`;
  if (n >= 1_000) return `${(n / 1000).toFixed(1)}k`;
  return String(n);
}

function fmtMiB(bytes) {
  if (!bytes) return "0 B";
  const mib = bytes / (1024 * 1024);
  if (mib >= 1024) return `${(mib / 1024).toFixed(2)} GiB`;
  if (mib >= 1) return `${mib.toFixed(1)} MiB`;
  const kib = bytes / 1024;
  if (kib >= 1) return `${kib.toFixed(0)} KiB`;
  return `${bytes} B`;
}

function fmtUsd(usd) {
  if (usd == null) return "—";
  return `$${usd.toFixed(3)}`;
}

function fmtPct(v) {
  if (v == null) return "—";
  return `${(v * 100).toFixed(1)}%`;
}

function initTheme() {
  const saved = localStorage.getItem("agent-db-lab-theme");
  const theme = saved || "light";
  document.documentElement.setAttribute("data-theme", theme);
  updateThemeButton(theme);
  document.getElementById("themeToggle").addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
    const next = cur === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("agent-db-lab-theme", next);
    updateThemeButton(next);
  });
}

function updateThemeButton(theme) {
  document.getElementById("themeToggle").textContent = theme === "dark" ? "Light mode" : "Dark mode";
}

/* ---------- Lightweight ClickHouse SQL syntax highlighter ---------- */
const SQL_KEYWORDS = new Set([
  "SELECT", "FROM", "WHERE", "PREWHERE", "GROUP", "BY", "HAVING", "ORDER", "LIMIT",
  "OFFSET", "WITH", "AS", "AND", "OR", "NOT", "IN", "IS", "NULL", "DESC", "ASC",
  "DISTINCT", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER", "CROSS", "ON", "USING",
  "UNION", "ALL", "CASE", "WHEN", "THEN", "ELSE", "END", "LIKE", "ILIKE", "BETWEEN",
  "SETTINGS", "FORMAT", "SHOW", "CREATE", "TABLE", "TABLES", "DESCRIBE", "EXPLAIN",
  "CAST", "TRUE", "FALSE", "EXISTS", "ARRAY", "GLOBAL", "ANY", "FINAL",
]);

function highlightSql(sql) {
  const src = String(sql || "");
  let out = "";
  let i = 0;
  const n = src.length;
  while (i < n) {
    // Line comment
    if (src[i] === "-" && src[i + 1] === "-") {
      let j = src.indexOf("\\n", i);
      if (j === -1) j = n;
      out += `<span class="sql-cmt">${esc(src.slice(i, j))}</span>`;
      i = j;
      continue;
    }
    // Single-quoted string
    if (src[i] === "'") {
      let j = i + 1;
      while (j < n) {
        if (src[j] === "\\\\" && j + 1 < n) { j += 2; continue; }
        if (src[j] === "'" && src[j + 1] === "'") { j += 2; continue; }
        if (src[j] === "'") { j++; break; }
        j++;
      }
      out += `<span class="sql-str">${esc(src.slice(i, j))}</span>`;
      i = j;
      continue;
    }
    // Number literal
    if (/[0-9]/.test(src[i]) && (i === 0 || !/[A-Za-z0-9_]/.test(src[i - 1]))) {
      let j = i;
      while (j < n && /[0-9.]/.test(src[j])) j++;
      out += `<span class="sql-num">${esc(src.slice(i, j))}</span>`;
      i = j;
      continue;
    }
    // Identifier / keyword / function call
    if (/[A-Za-z_]/.test(src[i])) {
      let j = i;
      while (j < n && /[A-Za-z0-9_]/.test(src[j])) j++;
      const word = src.slice(i, j);
      let k = j;
      while (k < n && src[k] === " ") k++;
      if (SQL_KEYWORDS.has(word.toUpperCase())) {
        out += `<span class="sql-kw">${esc(word)}</span>`;
      } else if (src[k] === "(") {
        out += `<span class="sql-fn">${esc(word)}</span>`;
      } else {
        out += esc(word);
      }
      i = j;
      continue;
    }
    out += esc(src[i]);
    i++;
  }
  return out;
}

/* ---------- Safe markdown renderer for final diagnosis ---------- */
function renderDiagnosisMarkdown(rawText) {
  let text = String(rawText || "").trim();
  let reasoning = "";
  while (text.startsWith("[reasoning summary]")) {
    const parts = text.split("\\n\\n");
    if (parts.length < 2) break;
    const headerLines = parts[0].split("\\n");
    if (headerLines.length === 2 && headerLines[1].trim().startsWith("**") && parts.length >= 3) {
      reasoning += (reasoning ? "\\n\\n" : "") + parts.slice(0, 2).join("\\n\\n").replace(/^\\[reasoning summary\\]\\n?/, "");
      text = parts.slice(2).join("\\n\\n").trim();
    } else {
      reasoning += (reasoning ? "\\n\\n" : "") + parts[0].replace(/^\\[reasoning summary\\]\\n?/, "");
      text = parts.slice(1).join("\\n\\n").trim();
    }
  }

  function formatInline(line) {
    let s = esc(line);
    s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
    s = s.replace(/\\*\\*([^*]+)\\*\\*/g, "<strong>$1</strong>");
    return s;
  }

  const lines = text.split("\\n");
  const htmlParts = [];
  let inList = false;
  let paraBuf = [];

  function flushPara() {
    if (paraBuf.length) {
      htmlParts.push(`<p>${paraBuf.map(formatInline).join(" ")}</p>`);
      paraBuf = [];
    }
  }
  function closeList() {
    if (inList) {
      htmlParts.push("</ul>");
      inList = false;
    }
  }

  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) {
      flushPara();
      closeList();
      continue;
    }
    const bullet = line.match(/^[-*]\\s+(.*)$/);
    if (bullet) {
      flushPara();
      if (!inList) {
        htmlParts.push("<ul>");
        inList = true;
      }
      htmlParts.push(`<li>${formatInline(bullet[1])}</li>`);
    } else {
      closeList();
      paraBuf.push(line);
    }
  }
  flushPara();
  closeList();

  return { bodyHtml: htmlParts.join(""), reasoning };
}

/* ---------- Inline preview parsers ---------- */
function parseListDatabases(preview) {
  try {
    const arr = JSON.parse(preview);
    if (Array.isArray(arr)) {
      const sys = new Set(["INFORMATION_SCHEMA", "information_schema", "system", "default"]);
      const interesting = arr.filter(x => !sys.has(x));
      return interesting.length ? interesting.join(", ") : arr.join(", ");
    }
  } catch {}
  return preview.slice(0, 120);
}

function parseListTables(preview, tableStats = null) {
  // Works even if the 4000-char preview truncated the JSON mid-object
  const tables = [];
  const nameRe = /"database":\\s*"[^"]+",\\s*"name":\\s*"([^"]+)"[\\s\\S]*?"total_rows":\\s*(\\d+)/g;
  let m;
  while ((m = nameRe.exec(preview)) !== null) {
    if (!tables.some(t => t.name === m[1])) {
      tables.push({ name: m[1], rows: Number(m[2]) });
    }
  }
  // Catch any last table whose total_rows was cut off by truncation
  const bareNameRe = /"database":\\s*"[^"]+",\\s*"name":\\s*"([^"]+)"/g;
  while ((m = bareNameRe.exec(preview)) !== null) {
    if (!tables.some(t => t.name === m[1])) {
      tables.push({ name: m[1], rows: null });
    }
  }
  // Merge complete run.table_stats when list_tables preview was truncated mid-JSON
  if (tableStats && typeof tableStats === "object") {
    for (const [name, st] of Object.entries(tableStats)) {
      const existing = tables.find(t => t.name === name);
      if (existing) {
        if (existing.rows == null && st.total_rows != null) existing.rows = Number(st.total_rows);
      } else if (preview.includes("observability") || tables.length > 0) {
        tables.push({ name, rows: st.total_rows != null ? Number(st.total_rows) : null });
      }
    }
  }
  tables.sort((a, b) => a.name.localeCompare(b.name));
  return tables;
}

function parsePipeTable(lines, maxRows = 4) {
  if (lines.length < 3) return null;
  const headerIdx = lines.findIndex((l, idx) => l.includes(" | ") && lines[idx + 1] && /^-{4,}$/.test(lines[idx + 1].trim()));
  if (headerIdx === -1) return null;
  const cols = lines[headerIdx].split(" | ").map(s => s.trim());
  const rows = [];
  for (let i = headerIdx + 2; i < lines.length; i++) {
    const line = lines[i].trim();
    if (!line || line.startsWith("[truncated:") || /^\\(\\d+ rows\\)$/.test(line) || line.startsWith("### ")) break;
    const cells = lines[i].split(" | ").map(s => s.trim());
    if (cells.length >= 2) rows.push(cells);
  }
  if (!rows.length) return null;
  return { cols, rows: rows.slice(0, maxRows), totalParsed: rows.length };
}

function renderMiniTable(tableObj, compactCols = null) {
  if (!tableObj || !tableObj.rows.length) return "";
  let colIndices = tableObj.cols.map((_, i) => i);
  if (compactCols) {
    const picked = compactCols
      .map(name => tableObj.cols.findIndex(c => c.toLowerCase() === name.toLowerCase()))
      .filter(idx => idx !== -1);
    if (picked.length >= 2) colIndices = picked;
  }
  const numCols = new Set();
  colIndices.forEach(ci => {
    const vals = tableObj.rows.map(r => r[ci] || "");
    if (vals.every(v => /^[+-]?\\d[\\d.,]*([x%]|ms)?$/.test(v.trim()))) numCols.add(ci);
  });

  const thead = colIndices.map(ci =>
    `<th class="${numCols.has(ci) ? "num" : ""}">${esc(tableObj.cols[ci])}</th>`
  ).join("");
  const tbody = tableObj.rows.map(r => {
    const tds = colIndices.map(ci => {
      const raw = r[ci] ?? "";
      const clipped = raw.length > 120 ? raw.slice(0, 117) + "…" : raw;
      return `<td class="${numCols.has(ci) ? "num" : ""}" title="${esc(raw)}">${esc(clipped)}</td>`;
    }).join("");
    return `<tr>${tds}</tr>`;
  }).join("");
  return `<table class="mini-table"><thead><tr>${thead}</tr></thead><tbody>${tbody}</tbody></table>`;
}

function renderInlinePreview(q) {
  const preview = (q.result_preview || "").trim();
  if (!preview || q.error) return "";
  const flags = q.flags || [];

  if (flags.includes("PRIMITIVE:diff_latency_ratio")) {
    const lines = preview.split("\\n");
    const regIdx = lines.findIndex(l => l.startsWith("### Top Latency Regressions"));
    const slice = regIdx >= 0 ? lines.slice(regIdx + 1) : lines;
    const tbl = parsePipeTable(slice, 5);
    if (tbl) {
      return `<div class="preview-inline">${renderMiniTable(tbl, ["service_name", "method_name", "p95_pre->post (peak)", "p95_ratio", "vol_ratio"])}</div>`;
    }
  }

  if (flags.includes("PRIMITIVE:diff_log_templates")) {
    const lines = preview.split("\\n");
    const summaryLine = lines.find(l => l.startsWith("Templates evaluated:")) || "";
    const spikeIdx = lines.findIndex(l => l.startsWith("### Newly Appeared"));
    const dropIdx = lines.findIndex(l => l.startsWith("### Dropped"));
    let html = "";
    if (summaryLine) html += `<div class="preview-headline">${esc(summaryLine)}</div>`;
    if (spikeIdx >= 0) {
      const spTbl = parsePipeTable(lines.slice(spikeIdx + 1, dropIdx > spikeIdx ? dropIdx : undefined), 3);
      if (spTbl) html += renderMiniTable(spTbl);
    }
    return html ? `<div class="preview-inline">${html}</div>` : "";
  }

  const lines = preview.split("\\n");
  const tbl = parsePipeTable(lines, 4);
  if (tbl) {
    return `<div class="preview-inline">${renderMiniTable(tbl)}</div>`;
  }
  return "";
}

/* ---------- Scorecard rendering ---------- */
function renderScorecard() {
  const sec = document.getElementById("scorecardSection");
  const body = document.getElementById("scorecardBody");
  const meta = document.getElementById("scorecardMeta");
  const clearBtn = document.getElementById("clearExpFilter");
  const experiments = state.manifest?.experiments || [];
  if (!experiments.length) {
    sec.style.display = "none";
    return;
  }
  sec.style.display = "block";
  const totalRuns = experiments.reduce((s, e) => s + e.n_runs, 0);
  meta.textContent = `${experiments.length} setups · ${totalRuns} runs · click a setup to filter`;
  clearBtn.style.display = state.selectedSetupFilter !== "ALL" ? "inline-flex" : "none";

  const bestPass1 = Math.max(...experiments.map(e => e.pass_at_1 || 0));
  const bestPassHat3 = Math.max(...experiments.map(e => e.pass_hat_3 || 0));
  const bestCost = Math.min(...experiments.map(e => e.avg_cost_usd || 999));
  const bestRows = Math.min(...experiments.map(e => e.avg_rows_scanned || 1e18));

  const rowsHtml = experiments.map(e => {
    const active = state.selectedSetupFilter === e.key ? "selected-exp" : "";
    return `
      <tr class="${active}" data-exp-key="${esc(e.key)}">
        <td>
          <span class="exp-code">${esc(e.key)}</span>
          <span class="exp-desc">${esc(e.title)}</span>
        </td>
        <td class="num ${e.pass_at_1 === bestPass1 ? "best-val" : ""}">${fmtPct(e.pass_at_1)}</td>
        <td class="num">${fmtPct(e.pass_at_3)}</td>
        <td class="num ${e.pass_hat_3 === bestPassHat3 ? "best-val" : ""}">${fmtPct(e.pass_hat_3)}</td>
        <td class="num">${fmtPct(e.right_service_rate)}</td>
        <td class="num ${e.avg_cost_usd === bestCost ? "best-val" : ""}">${fmtUsd(e.avg_cost_usd)}</td>
        <td class="num">${e.avg_turns.toFixed(1)}</td>
        <td class="num">${(e.wall_p50_ms / 1000).toFixed(1)}s</td>
        <td class="num">${e.avg_sql_queries.toFixed(1)}</td>
        <td class="num ${e.avg_rows_scanned === bestRows ? "best-val" : ""}">${fmtCount(Math.round(e.avg_rows_scanned))}</td>
        <td class="num">${fmtMiB(e.avg_read_bytes)}</td>
        <td class="num">${(e.avg_db_ms / 1000).toFixed(2)}s</td>
      </tr>`;
  }).join("");

  body.innerHTML = `
    <table class="score-table">
      <thead>
        <tr>
          <th>Setup</th>
          <th class="num">pass@1</th>
          <th class="num">pass@3</th>
          <th class="num">pass^3</th>
          <th class="num">Right Svc</th>
          <th class="num">Cost</th>
          <th class="num">Turns</th>
          <th class="num">Wall p50</th>
          <th class="num">SQL</th>
          <th class="num">Rows</th>
          <th class="num">Read</th>
          <th class="num">DB Time</th>
        </tr>
      </thead>
      <tbody>${rowsHtml}</tbody>
    </table>`;

  body.querySelectorAll("tr[data-exp-key]").forEach(tr => {
    tr.addEventListener("click", () => {
      const key = tr.getAttribute("data-exp-key");
      state.selectedSetupFilter = state.selectedSetupFilter === key ? "ALL" : key;
      document.getElementById("setupFilter").value = state.selectedSetupFilter;
      if (state.selectedSetupFilter !== "ALL") {
        setViewMode("runs");
      }
      renderScorecard();
      renderSidebar();
    });
  });
}

/* ---------- Sidebar rendering (By Incident vs All Runs) ---------- */
function getFilteredRuns() {
  const runs = state.manifest?.runs || [];
  const q = state.search.trim().toLowerCase();
  const filtered = runs.filter(r => {
    if (state.selectedSetupFilter !== "ALL" && r.setup_key !== state.selectedSetupFilter) return false;
    if (state.selectedOutcomeFilter === "PASS" && !r.passed) return false;
    if (state.selectedOutcomeFilter === "FAIL" && r.passed) return false;
    if (q) {
      const hay = `${r.incident_id} ${r.ground_truth_service} ${r.ground_truth_fault} ${r.setup_key} ${r.run_id} ${r.grade_reason}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  filtered.sort((a, b) => {
    if (state.sortBy === "turns_desc") return b.turns - a.turns || a.run_id.localeCompare(b.run_id);
    if (state.sortBy === "rows_desc") return b.read_rows - a.read_rows;
    if (state.sortBy === "wall_desc") return b.total_wall_ms - a.total_wall_ms;
    if (state.sortBy === "cost_desc") return b.cost_usd - a.cost_usd;
    return a.incident_id.localeCompare(b.incident_id)
      || a.setup_order - b.setup_order
      || a.seed - b.seed;
  });
  return filtered;
}

function getFilteredIncidents() {
  const incidents = state.manifest?.incidents || [];
  const q = state.search.trim().toLowerCase();
  if (!q) return incidents;
  return incidents.filter(inc =>
    `${inc.incident_id} ${inc.ground_truth_service} ${inc.ground_truth_fault} ${inc.alert_time_utc}`.toLowerCase().includes(q)
  );
}

function shortSetupName(key) {
  const map = { baseline: "base", comment_only: "comm", rollups_and_comments: "roll", primitives: "prim" };
  return map[key] || key.slice(0, 6);
}

function renderSidebar() {
  const listEl = document.getElementById("sidebarList");
  const countEl = document.getElementById("listCountLabel");
  const currentRunMeta = (state.manifest?.runs || []).find(r => r.run_id === state.selectedRunId);

  if (state.viewMode === "incidents") {
    const incidents = getFilteredIncidents();
    countEl.textContent = `${incidents.length} incidents`;
    listEl.innerHTML = incidents.map(inc => {
      const active = currentRunMeta && currentRunMeta.incident_id === inc.incident_id ? "active" : "";
      const badges = (inc.by_setup || []).map(s => {
        const cls = s.passes === s.total ? "all-pass" : (s.passes === 0 ? "all-fail" : "mixed");
        return `<span class="mini-exp ${cls}" title="${esc(s.setup_key)}: ${s.passes}/${s.total} pass">${esc(shortSetupName(s.setup_key))} ${s.passes}/${s.total}</span>`;
      }).join("");
      return `
        <div class="inc-row ${active}" data-inc="${esc(inc.incident_id)}">
          <div class="row-top">
            <span>${esc(inc.incident_id)} · ${esc(inc.ground_truth_service)}</span>
            <span class="pill pill-neutral">${esc(inc.ground_truth_fault)}</span>
          </div>
          <div class="inc-matrix">${badges}</div>
        </div>`;
    }).join("");

    listEl.querySelectorAll(".inc-row").forEach(el => {
      el.addEventListener("click", () => {
        const incId = el.getAttribute("data-inc");
        const currentSetup = currentRunMeta?.setup_key;
        const incRuns = (state.manifest?.runs || []).filter(r => r.incident_id === incId);
        // Prefer staying on the same setup if possible, else primitives, else first
        const target = incRuns.find(r => r.setup_key === currentSetup)
          || incRuns.find(r => r.setup_key === "primitives")
          || incRuns[0];
        if (target) selectRun(target.run_id);
      });
    });
    return;
  }

  const runs = getFilteredRuns();
  countEl.textContent = `${runs.length} runs`;
  listEl.innerHTML = runs.map(r => {
    const active = r.run_id === state.selectedRunId ? "active" : "";
    const verdict = r.passed
      ? `<span class="pill pill-pass">PASS</span>`
      : `<span class="pill pill-fail">FAIL</span>`;
    return `
      <div class="run-row ${active}" data-run-id="${esc(r.run_id)}">
        <div class="row-top">
          <span>${esc(r.incident_id)} · ${esc(r.setup_key)} <span style="color:var(--text-faint);font-weight:400">s${r.seed}</span></span>
          ${verdict}
        </div>
        <div class="row-sub">
          <span>${esc(r.ground_truth_service)} (${esc(r.ground_truth_fault)})</span>
          <span>· ${r.turns}t</span>
          <span>· ${fmtSecShort(r.total_wall_ms)}</span>
          <span>· ${fmtUsd(r.cost_usd)}</span>
        </div>
      </div>`;
  }).join("");

  listEl.querySelectorAll(".run-row").forEach(el => {
    el.addEventListener("click", () => selectRun(el.getAttribute("data-run-id")));
  });
}

/* ---------- Trace Detail Rendering (Appendix Style!) ---------- */
function buildQueryMetricLine(q) {
  const tel = q.telemetry || {};
  const ex = tel.explain || null;
  const durMs = tel.query_duration_ms != null ? tel.query_duration_ms : q.db_wall_ms;
  const parts = [];
  parts.push(`<b>${fmtMs(durMs)}</b>`);

  if (q.error) {
    parts.push(`<span style="color:var(--fail-text);font-weight:600">ERROR</span>`);
  } else {
    const retLabel = q.truncated ? `${q.rows_returned} returned (truncated)` : `${q.rows_returned} returned`;
    parts.push(retLabel);
  }

  if (tel.read_rows > 0) {
    const scanDetails = [];
    if (ex && ex.selected_granules != null && ex.total_granules != null) {
      scanDetails.push(`${ex.selected_granules}/${ex.total_granules} granules`);
    }
    if (tel.read_bytes >= 1024 * 1024) {
      scanDetails.push(fmtMiB(tel.read_bytes));
    }
    if (tel.memory_usage_bytes >= 10 * 1024 * 1024) {
      scanDetails.push(`${fmtMiB(tel.memory_usage_bytes)} RAM`);
    }
    const notableIdx = (ex?.secondary_indexes_used || []).filter(idx => idx !== "ts_minmax");
    if (notableIdx.length) {
      scanDetails.push(notableIdx.join(", "));
    }
    const suffix = scanDetails.length ? ` (${scanDetails.join(", ")})` : "";
    parts.push(`${fmtCount(tel.read_rows)} scanned${suffix}`);
  }
  return parts.join(" · ");
}

function renderQueryFlags(q) {
  const pills = [];
  const flags = q.flags || [];
  for (const f of flags) {
    if (f.startsWith("PRIMITIVE:")) {
      pills.push(`<span class="pill pill-prim">${esc(f.slice("PRIMITIVE:".length))}</span>`);
    } else if (f === "SQL_ERROR" || f === "FULL_SCAN" || f === "INDEX_MISS") {
      pills.push(`<span class="pill pill-fail">${esc(f.replace("_", " "))}</span>`);
    } else if (f === "ZERO_ROWS" || f === "DUPE_FLOOD") {
      pills.push(`<span class="pill pill-warn">${esc(f.replace("_", " "))}</span>`);
    } else if (f === "LIKE_RESCUED") {
      pills.push(`<span class="pill pill-info">LIKE RESCUED</span>`);
    }
  }
  return pills.join("");
}

function renderMcpCall(q, idx, totalCalls, tableStats = null) {
  const rawSql = q.sql || "";
  const isDbList = rawSql.startsWith("MCP: list_databases");
  const isTblList = rawSql.startsWith("MCP: list_tables");
  const callPrefix = totalCalls > 1 ? `Call ${idx + 1}/${totalCalls} · ` : "";

  if (isDbList) {
    const dbNames = parseListDatabases(q.result_preview || "");
    return `
      <div class="mcp-line">
        <div class="mcp-line-head">
          <div>
            <span class="mcp-meta">${esc(callPrefix)}</span>
            <span class="mcp-call-name">list_databases()</span>
            <span class="mcp-arrow">→</span>
            <span class="mcp-result-inline">${esc(dbNames)}</span>
          </div>
          <span class="mcp-meta">${fmtMs(q.db_wall_ms)}</span>
        </div>
      </div>`;
  }

  if (isTblList) {
    const tables = parseListTables(q.result_preview || "", tableStats);
    const cleanCall = q.caption || "list_tables(database='observability')";
    const chips = tables.map(t =>
      `<span class="table-chip">${esc(t.name)}${t.rows != null ? `<span>${fmtCount(t.rows)}</span>` : ""}</span>`
    ).join("");
    return `
      <div class="mcp-line">
        <div class="mcp-line-head">
          <div>
            <span class="mcp-meta">${esc(callPrefix)}</span>
            <span class="mcp-call-name">${esc(cleanCall)}</span>
          </div>
          <span class="mcp-meta">${fmtMs(q.db_wall_ms)} · ${(q.result_preview || "").length.toLocaleString()} chars</span>
        </div>
        ${chips ? `<div class="mcp-tables-list">${chips}</div>` : ""}
        <details class="sub-detail" style="margin-top:6px">
          <summary>Table DDL &amp; comments</summary>
          <pre class="raw-pre">${esc(q.result_preview || "")}</pre>
        </details>
      </div>`;
  }

  return `
    <div class="mcp-line">
      <div class="mcp-line-head">
        <div><span class="mcp-meta">${esc(callPrefix)}</span><span class="mcp-call-name">${esc(rawSql.replace(/^MCP:\\s*/, ""))}</span></div>
        <span class="mcp-meta">${fmtMs(q.db_wall_ms)}</span>
      </div>
      ${q.result_preview ? `<details class="sub-detail"><summary>Output</summary><pre class="raw-pre">${esc(q.result_preview)}</pre></details>` : ""}
    </div>`;
}

function renderSqlQueryCard(q, idx, totalCalls) {
  const prefix = totalCalls > 1 ? `Query ${idx + 1}/${totalCalls}: ` : "Query: ";
  const caption = q.caption || q.query_intent || "SQL query";
  const formattedSql = q.formatted_sql || q.sql || "";
  const tel = q.telemetry || {};
  const ex = tel.explain || null;
  const flagsHtml = renderQueryFlags(q);
  const tableTag = q.target_table ? `<span class="pill pill-neutral">${esc(q.target_table)}</span>` : "";
  const inlinePreview = renderInlinePreview(q);
  const errHtml = q.error ? `<div class="error-banner">${esc(q.error)}</div>` : "";
  const qIdSafe = esc(q.query_id || `q_${idx}`);

  const fullResultLabel = q.rows_returned > 0
    ? `Full result (${q.rows_shown}${q.rows_returned > q.rows_shown ? ` of ${q.rows_returned}` : ""} rows${q.truncated ? ", truncated" : ""})`
    : "Raw output";

  const extraFlags = (q.flags || []).join(", ") || "none";
  const granPct = q.granule_selectivity != null ? `${(q.granule_selectivity * 100).toFixed(2)}%` : "n/a";
  const proj50 = q.projected_50tb_cold_scan_gb != null ? `${q.projected_50tb_cold_scan_gb} GB` : "n/a";
  const secIdx = ex?.secondary_indexes_used?.length ? ex.secondary_indexes_used.join(", ") : "none";

  return `
    <div class="query-card ${q.error ? "has-error" : ""}">
      <div class="query-card-head">
        <div class="query-caption">
          <span>-- ${esc(prefix)}<strong>${esc(caption)}</strong></span>
        </div>
        <div class="query-head-right">
          ${tableTag}
          ${flagsHtml}
          <button class="copy-btn" data-copy-sql="${qIdSafe}" title="Copy SQL">Copy</button>
        </div>
      </div>
      <pre class="sql-code" id="sql_${qIdSafe}">${highlightSql(formattedSql)}</pre>
      <div class="query-result-bar">
        <div class="result-metrics">
          <span class="arrow">=&gt;</span>
          <span>${buildQueryMetricLine(q)}</span>
        </div>
        ${errHtml}
        ${inlinePreview}
        <div class="disclosure-row">
          ${q.result_preview && !q.error ? `
            <details class="sub-detail">
              <summary>${esc(fullResultLabel)}</summary>
              <pre class="raw-pre">${esc(q.result_preview)}</pre>
            </details>` : ""}
          <details class="sub-detail">
            <summary>EXPLAIN &amp; ClickHouse telemetry</summary>
            <div class="telemetry-grid">
              <span>wall: <b>${fmtMs(q.db_wall_ms)}</b></span>
              <span>ch_exec: <b>${fmtMs(tel.query_duration_ms)}</b></span>
              <span>read: <b>${fmtMiB(tel.read_bytes || 0)}</b> (${(tel.read_rows || 0).toLocaleString()} rows)</span>
              <span>ram: <b>${fmtMiB(tel.memory_usage_bytes || 0)}</b></span>
              <span>pk: <b>${ex ? (ex.primary_key_used ? "yes" : "no") : "?"}</b></span>
              <span>skip_idx: <b>${esc(secIdx)}</b></span>
              <span>granule_sel: <b>${esc(granPct)}</b></span>
              <span>50TB_proj: <b>${esc(proj50)}</b></span>
              <span>flags: <b>${esc(extraFlags)}</b></span>
            </div>
            ${ex?.raw_explain ? `<pre class="raw-pre">${esc(ex.raw_explain)}</pre>` : ""}
          </details>
        </div>
      </div>
    </div>`;
}

function renderTraceDetail(run) {
  const pane = document.getElementById("tracePane");
  if (!run) {
    pane.innerHTML = `<div class="empty-state">Select an incident or run on the left to inspect its trace.</div>`;
    return;
  }

  const grade = run.grade || { passed: run.mentioned_ground_truth_service, reason: "" };
  const allQueries = (run.turns || []).flatMap(t => t.queries || []);
  const sqlQueries = allQueries.filter(q => !(q.sql || "").trim().toUpperCase().startsWith("MCP:"));
  const totalRowsScanned = sqlQueries.reduce((s, q) => s + (q.telemetry?.read_rows || 0), 0);
  const totalBytesScanned = sqlQueries.reduce((s, q) => s + (q.telemetry?.read_bytes || 0), 0);

  // Build cross-setup + seed switcher for this incident
  const sameIncRuns = (state.manifest?.runs || []).filter(r => r.incident_id === run.incident_id);
  const setupGroups = new Map();
  for (const r of sameIncRuns) {
    if (!setupGroups.has(r.setup_key)) setupGroups.set(r.setup_key, []);
    setupGroups.get(r.setup_key).push(r);
  }
  const orderedSetups = [...setupGroups.entries()].sort((a, b) => a[1][0].setup_order - b[1][0].setup_order);
  const setupPillsHtml = orderedSetups.map(([key, items]) => {
    const passes = items.filter(x => x.passed).length;
    const dotCls = passes === items.length ? "dot-pass" : (passes === 0 ? "dot-fail" : "dot-mixed");
    const active = key === run.setup_key ? "active" : "";
    const target = items.find(x => x.seed === run.seed) || items[0];
    return `<button class="setup-pill ${active}" data-jump-run="${esc(target.run_id)}"><span class="dot ${dotCls}"></span>${esc(key)} ${passes}/${items.length}</button>`;
  }).join("");

  const currentSetupRuns = (setupGroups.get(run.setup_key) || []).sort((a, b) => a.seed - b.seed);
  const seedPillsHtml = currentSetupRuns.length > 1
    ? currentSetupRuns.map(r => {
        const active = r.run_id === run.run_id ? "active" : "";
        const dotCls = r.passed ? "dot-pass" : "dot-fail";
        return `<button class="seed-pill ${active}" data-jump-run="${esc(r.run_id)}"><span class="dot ${dotCls}"></span>s${r.seed}</button>`;
      }).join("")
    : "";

  const verdictBadge = grade.passed
    ? `<span class="pill pill-pass">PASS</span>`
    : `<span class="pill pill-fail">FAIL · ${esc(grade.reason || "did not pass")}</span>`;

  const rawJsonHref = run._data_path ? `./${run._data_path}` : null;

  const headerHtml = `
    <div class="trace-header">
      <div class="trace-header-top">
        <div>
          <h2 class="trace-title">
            <span>${esc(run.incident_id)}</span>
            <span style="color:var(--text-faint);font-weight:400">/</span>
            <span style="font-family:var(--mono);font-size:15px">${esc(run.setup_key || run.experiment_name)}</span>
            ${verdictBadge}
          </h2>
          <div class="trace-gt">
            Ground truth: <code>${esc(run.ground_truth_service)}</code> (<code>${esc(run.ground_truth_fault)}</code>)
            · Alert: <code>${esc(run.alert_time_utc)} UTC</code>
            · Model: <code>${esc(run.model)}</code>
          </div>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          <button class="btn btn-subtle" id="copyLinkBtn">Copy link</button>
          ${rawJsonHref ? `<a class="btn btn-subtle" href="${esc(rawJsonHref)}" target="_blank" rel="noopener">Raw JSON</a>` : ""}
        </div>
      </div>

      ${orderedSetups.length > 1 || seedPillsHtml ? `
        <div class="compare-bar">
          <div class="setup-pills">${setupPillsHtml}</div>
          <div class="seed-pills">${seedPillsHtml}</div>
        </div>` : ""}

      <div class="run-summary-strip">
        <span><b>${run.turns.length}</b> turns</span>
        <span><b>${fmtSecShort(run.total_llm_ms)}</b> LLM</span>
        <span><b>${fmtMs(run.total_db_ms)}</b> DB</span>
        <span><b>${sqlQueries.length}</b> SQL queries</span>
        <span><b>${fmtCount(totalRowsScanned)}</b> rows (${fmtMiB(totalBytesScanned)})</span>
        <span><b>${fmtUsd(run.cost_usd)}</b> est. cost</span>
      </div>
    </div>`;

  // Render chronological turns (Turn 1 ... Turn N)
  const turnsHtml = (run.turns || []).map((turn, idx) => {
    const queries = turn.queries || [];
    const isFinalTurn = queries.length === 0 && idx === run.turns.length - 1;

    if (isFinalTurn) {
      const parsed = renderDiagnosisMarkdown(run.final_response || turn.assistant_text || "");
      const reasoningHtml = parsed.reasoning
        ? `<details class="reasoning-box"><summary>Model reasoning summary</summary><div class="reasoning-body">${esc(parsed.reasoning)}</div></details>`
        : "";
      const verdictTag = grade.passed
        ? `<span class="pill pill-pass">PASS</span>`
        : `<span class="pill pill-fail">FAIL</span>`;
      return `
        <section class="turn-section">
          <div class="turn-heading">
            <div class="turn-heading-main">
              <span>Turn ${turn.turn_idx} — Final diagnosis</span>
              <span class="turn-timing">(${fmtSecShort(turn.llm_wall_ms)} LLM)</span>
              ${verdictTag}
            </div>
          </div>
          ${reasoningHtml}
          <div class="diagnosis-card ${grade.passed ? "" : "is-fail"}">
            ${parsed.bodyHtml || `<p>${esc(run.final_response || "(no final response)")}</p>`}
            <div class="diagnosis-verdict-foot">
              <span>Strict grade: <b>${grade.passed ? "PASS" : "FAIL"}</b>${!grade.passed && grade.reason ? ` (${esc(grade.reason)})` : ""}</span>
              <span>Ground truth: <code>${esc(run.ground_truth_service)}</code> (${esc(run.ground_truth_fault)})</span>
            </div>
          </div>
        </section>`;
    }

    const allMcp = queries.every(q => (q.sql || "").trim().toUpperCase().startsWith("MCP:"));
    const allSql = queries.every(q => !(q.sql || "").trim().toUpperCase().startsWith("MCP:"));
    let noun = "calls";
    if (queries.length === 1) {
      noun = allMcp ? "MCP call" : "query";
    } else if (allSql) {
      noun = "parallel queries";
    } else {
      noun = "parallel calls";
    }
    const charsNote = turn.tool_result_chars >= 20_000
      ? `, ${(turn.tool_result_chars / 1000).toFixed(1)}k chars returned`
      : "";

    const midReasoning = turn.assistant_text && turn.assistant_text.trim()
      ? `<details class="reasoning-box"><summary>Agent note / reasoning</summary><div class="reasoning-body">${esc(turn.assistant_text.replace(/^\\[reasoning summary\\]\\n?/, ""))}</div></details>`
      : "";

    const bodyCards = queries.map((q, qIdx) => {
      if ((q.sql || "").trim().toUpperCase().startsWith("MCP:")) {
        return renderMcpCall(q, qIdx, queries.length, run.table_stats);
      }
      return renderSqlQueryCard(q, qIdx, queries.length);
    }).join("");

    return `
      <section class="turn-section">
        <div class="turn-heading">
          <div class="turn-heading-main">
            <span>Turn ${turn.turn_idx} — ${queries.length} ${noun}</span>
            <span class="turn-timing">(${fmtSecShort(turn.llm_wall_ms)} LLM, ${fmtMs(turn.db_batch_wall_ms)} DB${charsNote})</span>
          </div>
        </div>
        ${midReasoning}
        ${bodyCards}
      </section>`;
  }).join("");

  // Fallback if run hit max_turns without a final zero-query turn
  const lastTurn = (run.turns || [])[run.turns.length - 1];
  let fallbackFinal = "";
  if (lastTurn && (lastTurn.queries || []).length > 0 && run.final_response) {
    const parsed = renderDiagnosisMarkdown(run.final_response);
    fallbackFinal = `
      <section class="turn-section">
        <div class="turn-heading">
          <div class="turn-heading-main">
            <span>Final status</span>
            ${verdictBadge}
          </div>
        </div>
        <div class="diagnosis-card ${grade.passed ? "" : "is-fail"}">${parsed.bodyHtml}</div>
      </section>`;
  }

  pane.innerHTML = headerHtml + turnsHtml + fallbackFinal;

  // Bind switcher buttons
  pane.querySelectorAll("[data-jump-run]").forEach(btn => {
    btn.addEventListener("click", () => selectRun(btn.getAttribute("data-jump-run")));
  });

  // Bind Copy link button
  const copyLinkBtn = document.getElementById("copyLinkBtn");
  if (copyLinkBtn) {
    copyLinkBtn.addEventListener("click", async () => {
      const url = `${location.origin}${location.pathname}#run=${encodeURIComponent(run.run_id)}`;
      try {
        await navigator.clipboard.writeText(url);
        copyLinkBtn.textContent = "Copied!";
        setTimeout(() => { copyLinkBtn.textContent = "Copy link"; }, 1400);
      } catch {
        location.hash = `run=${encodeURIComponent(run.run_id)}`;
      }
    });
  }

  // Bind SQL copy buttons
  pane.querySelectorAll("[data-copy-sql]").forEach(btn => {
    btn.addEventListener("click", async () => {
      const id = btn.getAttribute("data-copy-sql");
      const el = document.getElementById(`sql_${id}`);
      if (!el) return;
      try {
        await navigator.clipboard.writeText(el.textContent || "");
        btn.textContent = "Copied";
        setTimeout(() => { btn.textContent = "Copy"; }, 1200);
      } catch {}
    });
  });
}

/* ---------- Data loading & navigation ---------- */
async function loadRun(runId) {
  if (state.runCache.has(runId)) return state.runCache.get(runId);
  const meta = (state.manifest?.runs || []).find(r => r.run_id === runId);
  if (!meta) return null;
  if (EMBEDDED_BUNDLE && EMBEDDED_BUNDLE.runs_by_id && EMBEDDED_BUNDLE.runs_by_id[runId]) {
    const run = EMBEDDED_BUNDLE.runs_by_id[runId];
    state.runCache.set(runId, run);
    return run;
  }
  const resp = await fetch(`./${meta.data_path}`);
  if (!resp.ok) throw new Error(`Failed to fetch ${meta.data_path} (${resp.status})`);
  const run = await resp.json();
  run._data_path = meta.data_path;
  state.runCache.set(runId, run);
  return run;
}

async function selectRun(runId, pushHash = true) {
  state.selectedRunId = runId;
  renderSidebar();
  if (pushHash) {
    const desired = `#run=${encodeURIComponent(runId)}`;
    if (location.hash !== desired) history.replaceState(null, "", desired);
  }
  const pane = document.getElementById("tracePane");
  if (!state.runCache.has(runId)) {
    pane.innerHTML = `<div class="loading-state">Loading trace ${esc(runId)}...</div>`;
  }
  try {
    const run = await loadRun(runId);
    if (state.selectedRunId === runId) {
      renderTraceDetail(run);
      window.scrollTo({ top: 0, behavior: "instant" });
    }
  } catch (err) {
    pane.innerHTML = `<div class="empty-state">Could not load trace: ${esc(err.message)}</div>`;
  }
}

function setViewMode(mode) {
  state.viewMode = mode;
  document.querySelectorAll("#viewModeTabs .seg-tab").forEach(btn => {
    btn.classList.toggle("active", btn.getAttribute("data-mode") === mode);
  });
  const isRuns = mode === "runs";
  document.getElementById("runFiltersRow").style.display = isRuns ? "flex" : "none";
  document.getElementById("sortRow").style.display = isRuns ? "flex" : "none";
}

function parseHashRunId() {
  const m = location.hash.match(/run=([^&]+)/);
  return m ? decodeURIComponent(m[1]) : null;
}

async function boot() {
  initTheme();
  try {
    if (EMBEDDED_BUNDLE && EMBEDDED_BUNDLE.manifest) {
      state.manifest = EMBEDDED_BUNDLE.manifest;
    } else {
      const resp = await fetch("./data/manifest.json");
      if (!resp.ok) throw new Error(`HTTP ${resp.status} loading data/manifest.json`);
      state.manifest = await resp.json();
    }
  } catch (err) {
    document.getElementById("tracePane").innerHTML =
      `<div class="empty-state">Failed to load trace manifest: ${esc(err.message)}</div>`;
    return;
  }

  // Populate setup dropdown
  const sf = document.getElementById("setupFilter");
  (state.manifest.experiments || []).forEach(exp => {
    const opt = document.createElement("option");
    opt.value = exp.key;
    opt.textContent = exp.key;
    sf.appendChild(opt);
  });

  if (state.manifest.featured_run_id) {
    const fBtn = document.getElementById("featuredBtn");
    fBtn.style.display = "inline-flex";
    fBtn.addEventListener("click", () => selectRun(state.manifest.featured_run_id));
  }

  document.getElementById("brandSubtitle").textContent =
    `${(state.manifest.runs || []).length} runs · ${(state.manifest.incidents || []).length} incidents · ClickHouse MCP`;

  // Wire controls
  document.querySelectorAll("#viewModeTabs .seg-tab").forEach(btn => {
    btn.addEventListener("click", () => {
      setViewMode(btn.getAttribute("data-mode"));
      renderSidebar();
    });
  });
  document.getElementById("searchBox").addEventListener("input", e => {
    state.search = e.target.value;
    renderSidebar();
  });
  sf.addEventListener("change", e => {
    state.selectedSetupFilter = e.target.value;
    renderScorecard();
    renderSidebar();
  });
  document.getElementById("outcomeFilter").addEventListener("change", e => {
    state.selectedOutcomeFilter = e.target.value;
    renderSidebar();
  });
  document.getElementById("sortSelect").addEventListener("change", e => {
    state.sortBy = e.target.value;
    renderSidebar();
  });
  document.getElementById("clearExpFilter").addEventListener("click", () => {
    state.selectedSetupFilter = "ALL";
    sf.value = "ALL";
    renderScorecard();
    renderSidebar();
  });
  document.getElementById("toggleScorecard").addEventListener("click", () => {
    state.scorecardOpen = !state.scorecardOpen;
    document.getElementById("scorecardBody").classList.toggle("collapsed", !state.scorecardOpen);
    document.getElementById("toggleScorecard").textContent = state.scorecardOpen ? "Hide" : "Show";
  });

  window.addEventListener("hashchange", () => {
    const h = parseHashRunId();
    if (h && h !== state.selectedRunId) selectRun(h, false);
  });

  document.addEventListener("keydown", e => {
    if (e.target && ["INPUT", "TEXTAREA", "SELECT"].includes(e.target.tagName)) return;
    if (e.key === "/") {
      e.preventDefault();
      document.getElementById("searchBox").focus();
      return;
    }
    if (e.key !== "j" && e.key !== "k") return;
    const delta = e.key === "j" ? 1 : -1;
    if (state.viewMode === "runs") {
      const runs = getFilteredRuns();
      const idx = runs.findIndex(r => r.run_id === state.selectedRunId);
      const next = runs[Math.max(0, Math.min(runs.length - 1, idx + delta))];
      if (next) selectRun(next.run_id);
    } else {
      const incs = getFilteredIncidents();
      const curMeta = (state.manifest.runs || []).find(r => r.run_id === state.selectedRunId);
      const idx = incs.findIndex(i => i.incident_id === curMeta?.incident_id);
      const nextInc = incs[Math.max(0, Math.min(incs.length - 1, idx + delta))];
      if (nextInc) {
        const incRuns = (state.manifest.runs || []).filter(r => r.incident_id === nextInc.incident_id);
        const target = incRuns.find(r => r.setup_key === curMeta?.setup_key) || incRuns[0];
        if (target) selectRun(target.run_id);
      }
    }
  });

  renderScorecard();
  const initialId = parseHashRunId()
    || state.manifest.featured_run_id
    || (state.manifest.runs && state.manifest.runs[0]?.run_id);
  if (initialId) {
    await selectRun(initialId, false);
  } else {
    renderSidebar();
  }
}

boot();
</script>
</body>
</html>
"""
