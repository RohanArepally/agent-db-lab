# agent-db-lab

Minimal, manually readable experiment harness for observing **how LLM agents naturally query ClickHouse** (with a clean `DatabaseAdapter` seam to add PostgreSQL next) during real SRE log and trace investigations.

## What This Measures
- **Query shapes & intent:** schema probes, `ILIKE`/regex vs. explicit `hasToken`, `GROUP BY` aggregations, `trace_id` lookups, chronological context expansion.
- **Natural index usage:** whether an agent notices `INDEX ... TYPE text(...)` or primary keys in `SHOW CREATE TABLE` without prompt coaching—and whether ClickHouse 26.2+ rescues naive `ILIKE` via dictionary scan (`LIKE_RESCUED`).
- **Sync vs. parallel tool calls:** `parallel_tool_calls=True` is enabled so you see directly when the model fans out queries in parallel.
- **Agentic speculation / redundancy:** turn-to-turn time-window overlap (`RE_SCAN`), duplicate-row flooding (`DUPE_FLOOD`), `ZERO_ROWS` loops, and scale-invariant `granule_selectivity` + 50 TB cold S3 projections.

## Code Map (Read Top-to-Bottom in ~15 Minutes)
- `src/agent_db_lab/models.py` — Plain dataclasses for incidents, queries, turns, and run traces.
- `src/agent_db_lab/dataset.py` — Downloads `phamquiluan/RCAEval` Train Ticket (`re2tt` + `re3tt`), runs Phase 0 solvability audit, and streams zero-leakage stitched Parquet with 2-hour gaps.
- `src/agent_db_lab/db/base.py` & `clickhouse.py` — Pluggable `DatabaseAdapter` + ClickHouse HTTP client, `bench_raw` vs. `bench_indexed` DDLs, `system.query_log`, and `EXPLAIN indexes = 1` parser.
- `src/agent_db_lab/agent/prompts.py` & `openai_loop.py` — Neutral baseline prompt + ~150-line OpenAI tool loop with parallel batch execution.
- `src/agent_db_lab/analysis.py` — Pure functions computing index hits, predicate style, template uniqueness, turn overlap, and 50 TB S3 projection.
- `src/agent_db_lab/modal_runner.py` — One-time ClickHouse `snapshot_filesystem()` builder + throttled parallel Modal Sandbox fan-out.
- `src/agent_db_lab/viewer.py` — Consolidates `traces.parquet` (DuckDB-queryable) + generates a self-contained single-file `report.html`.

## Quickstart

### 1. Install environment (`uv`, Python 3.12)
```bash
cd /Users/rohanarepally/code/agent-db-lab
uv sync --extra dev
```

### 2. Phase 0: Download & Audit RCAEval Train Ticket
Checks which cases actually have observable clues in `logs` + `traces` before running any agents:
```bash
uv run agent-db-lab audit --download --suites re2tt re3tt
```

### 3. Build Zero-Leakage Stitched Dataset
Stitches all downloaded cases onto a clean synthetic timeline with 2-hour empty gaps between cases, stripping all case/fault labels from `data/processed/stitched/`:
```bash
uv run agent-db-lab build-dataset --suites re2tt re3tt
```

### 4. Build Reusable ClickHouse Snapshot on Modal (One-Time)
Make sure you have an OpenAI API key stored as a Modal Secret named `openai-secret` (containing `OPENAI_API_KEY`):
```bash
uv run modal secret create openai-secret OPENAI_API_KEY=sk-...
uv run agent-db-lab build-snapshot
```
This loads `bench_raw` and `bench_indexed` into `clickhouse-server`, materializes the GA `text` + `bloom_filter` + `minmax` indexes, verifies `EXPLAIN indexes = 1`, and saves the snapshot ID in `.modal_snapshot.json`.

### 5. Run a 5-Incident Smoke Test on Modal
```bash
uv run agent-db-lab run-modal \
  --experiment smoke_v1 \
  --model gpt-6.2-sol \
  --reasoning-effort medium \
  --schema-variants raw indexed \
  --prompt-variants neutral \
  --limit 5 \
  --max-concurrency 5
```
*(Scale later by raising `--limit 30 --max-concurrency 15` or adding `--prompt-variants neutral hinted`.)*

### 6. Pull Traces & Open the Interactive HTML Viewer
```bash
uv run agent-db-lab view --experiment smoke_v1 --pull-modal
open results/smoke_v1/report.html
```
You can also slice all runs in 1 second with DuckDB:
```bash
duckdb -c "SELECT schema_variant, query_intent, count(*) AS n, round(avg(granule_selectivity)*100, 1) AS avg_granule_pct FROM 'results/smoke_v1/traces.parquet' GROUP BY 1, 2 ORDER BY 1, n DESC"
```

## Development Checks
```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run pytest -v
```
