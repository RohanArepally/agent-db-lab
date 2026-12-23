# agent-db-lab

Minimal, readable experiment harness and trace archive for studying **how LLM SRE agents query ClickHouse at scale**.

**[Browse all 240 interactive agent traces live →](https://rohanarepally.github.io/agent-db-lab/)**

Companion repository for [*Notes on how agents query ClickHouse*](https://roarepally.com/blog/notes-on-how-agents-query-clickhouse).

## Published Results (240 Runs · 20 RCAEval Incidents × 3 Seeds × 4 Setups)

All four experiments ran `gpt-6.2-sol` (`reasoning_effort=medium`) against the same stitched 93M-row ClickHouse 26.11 observability corpus (`22.6M` logs + `70.4M` traces from RCAEval Train Ticket `RE2-TT` + `RE3-TT`), using the official `mcp-clickhouse` server under a `512 MB` per-query memory limit and `30s` query timeout.

| Setup | Description | `pass@1` | `pass@3` | `pass^3` | Right Svc | Avg Cost | Avg Turns | Wall p50 | SQL Queries | Rows Scanned | Uncomp Read | DB Time |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline` | SQL + raw `logs` / `traces` | 80.0% | 90.0% | 60.0% | 88.3% | $0.090 | 8.8 | 33.3s | 15.0 | 7.71M | 182.9 MiB | 1.35s |
| `comment_only` | + table `COMMENT` metadata | 80.0% | 90.0% | 65.0% | 90.0% | $0.089 | 8.3 | 29.4s | 13.0 | 1.82M | 141.1 MiB | 1.71s |
| `rollups_and_comments` | + 1-min rollup tables (`traces_1m`, `logs_1m_templates`) | 83.3% | 95.0% | 75.0% | 91.7% | $0.093 | 8.0 | 31.2s | 13.0 | 0.93M | 109.4 MiB | 0.97s |
| `primitives` | + `diff_latency_ratio` & `diff_log_templates` MCP tools | **93.3%** | **95.0%** | **90.0%** | **100.0%** | **$0.070** | **6.9** | **26.7s** | **10.6** | **0.80M** | **107.7 MiB** | **0.97s** |

### Querying the Published Traces Directly

The published per-run JSON traces and flattened Parquet files live under [`docs/data/`](docs/data/):
- **Interactive web viewer:** [`https://rohanarepally.github.io/agent-db-lab/`](https://rohanarepally.github.io/agent-db-lab/)
- **Raw per-run JSON traces:** `docs/data/runs/<setup>/<run_id>.json` (240 runs)
- **Flattened DuckDB Parquet:** `docs/data/parquet/<setup>.parquet`

Slice all 240 runs in one second with DuckDB:
```bash
duckdb -c "
SELECT
  experiment_name,
  count(DISTINCT run_id) AS runs,
  count(*) FILTER (WHERE NOT starts_with(upper(trim(sql)), 'MCP:')) AS sql_queries,
  round(sum(read_rows) / 1e6 / count(DISTINCT run_id), 2) AS avg_rows_m,
  round(sum(read_bytes) / 1048576.0 / count(DISTINCT run_id), 1) AS avg_mib
FROM 'docs/data/parquet/*.parquet'
GROUP BY 1
ORDER BY 1;
"
```

## Code Map

- `src/agent_db_lab/models.py` — Plain dataclasses for incidents, queries, turns, and run traces.
- `src/agent_db_lab/dataset.py` — Downloads `phamquiluan/RCAEval` Train Ticket (`re2tt` + `re3tt`), runs Phase 0 solvability audit, and stitches zero-leakage Parquet with 2-hour gaps.
- `src/agent_db_lab/db/base.py` & `clickhouse.py` — Pluggable `DatabaseAdapter`, ClickHouse HTTP client, DDLs, `system.query_log` scraping, and `EXPLAIN indexes = 1` parser.
- `src/agent_db_lab/agent/mcp_clickhouse_loop.py` — Official `mcp-clickhouse` stdio runner with parallel tool batches and post-run telemetry collection.
- `src/agent_db_lab/agent/observability_primitives.py` — Generic baseline-vs-incident `diff_latency_ratio` and `diff_log_templates` MCP tools backed by 1-minute ClickHouse rollups.
- `src/agent_db_lab/agent/openai_loop.py` & `prompts.py` — Minimal OpenAI Responses API loop and neutral/hinted prompts.
- `src/agent_db_lab/analysis.py` — Pure functions tagging query intent, predicate style, index hits, turn overlap, and 50 TB cold S3 projections.
- `src/agent_db_lab/grading.py` — Strict zero-partial-credit root-cause grading and unbiased `pass@k` / `pass^k` estimators.
- `src/agent_db_lab/modal_runner.py` — Reusable ClickHouse `snapshot_filesystem()` builder + isolated parallel Modal Sandbox runner.
- `src/agent_db_lab/contention.py` — Multi-agent concurrent SQL replay harness for measuring ClickHouse contention.
- `src/agent_db_lab/viewer.py` & `viewer_html.py` — SQL pretty-printer, query captioner, Parquet exporter, single-file `report.html`, and GitHub Pages static site generator (`docs/`).

## Reproducing the Experiments

### 1. Install (`uv`, Python 3.12+)
```bash
git clone https://github.com/RohanArepally/agent-db-lab.git
cd agent-db-lab
uv sync --extra dev
```

### 2. Download, Audit & Stitch RCAEval Train Ticket
```bash
uv run agent-db-lab audit --download --suites re2tt re3tt
uv run agent-db-lab build-dataset --suites re2tt re3tt
```

### 3. Build Reusable ClickHouse Snapshots on Modal (One-Time)
```bash
uv run modal secret create openai-secret OPENAI_API_KEY=sk-...
uv run agent-db-lab build-snapshot
uv run agent-db-lab build-agent-native-snapshot
```

### 4. Run an Experiment Arm on Modal
```bash
uv run agent-db-lab run-modal \
  --experiment experiment_primitives_512mb \
  --snapshot-file .modal_snapshot_agent_native.json \
  --schema-variants agent_native \
  --enable-observability-primitives \
  --max-memory-mb 512 \
  --limit 20 \
  --seeds 3 \
  --max-concurrency 15
```

### 5. Build the Local or Static Trace Viewer
```bash
# Single-experiment standalone report.html
uv run agent-db-lab view --experiment experiment_primitives_512mb --pull-modal

# Multi-experiment GitHub Pages static site (docs/)
uv run agent-db-lab build-site --output-dir docs
```

## Development Checks
```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run pytest -v
```
