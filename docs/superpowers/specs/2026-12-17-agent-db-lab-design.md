# Design Doc: `agent-db-lab` — Observing How LLM Agents Query ClickHouse

## 1. Intent & Why

We want to **observe how LLM agents naturally query databases** during real SRE log and trace investigations—specifically:
- What kinds of queries agents write (schema probes, `ILIKE`/regex vs. index-friendly predicates, `GROUP BY`, `trace_id` lookups, chronological neighborhood expansion).
- Whether agents **naturally discover and use indexes** (ClickHouse primary sort keys, GA `text` inverted indexes, `bloom_filter` / `set` skip indexes) without hand-holding.
- Whether agents query **synchronously** (1 query per turn) or fan out **in parallel**, and how much turn-to-turn query overlap / redundancy aligns with UC Berkeley's **agentic speculation** thesis.

The primary workflow is **fast manual trace reading** backed by real ClickHouse engine telemetry (`system.query_log`, `EXPLAIN indexes = 1`), starting super simple with ClickHouse and keeping the database boundary clean so PostgreSQL can drop in next.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- **Clean, readable, manually auditable Python codebase** in `/Users/rohanarepally/code/agent-db-lab` (git-initialized, `uv`-managed, strict typing, `ruff` + `mypy` + `pytest`, zero heavy agent frameworks).
- **Zero-leakage SRE dataset** built from Hugging Face `phamquiluan/RCAEval` Train Ticket (`re2tt_*` and `re3tt_*`), audited in Phase 0 so evaluated incidents have real clues in `logs` + `traces`.
- **Pluggable boundaries:**
  - `DatabaseAdapter` (implemented first for `clickhouse-server`; ready for PostgreSQL next).
  - `AgentRunner` (implemented first as a ~120-line pure-Python OpenAI tool loop with `parallel_tool_calls=True`; ready to plug in `codex exec` later).
- **Real engine telemetry** from `clickhouse-server` inside each sandbox (`system.query_log` joined by `query_id`, `read_rows`, `read_bytes`, `memory_usage`, granule/index usage via `EXPLAIN indexes = 1` and `ProfileEvents`), plus scale-invariant metrics (`scan_fraction`, `granule_selectivity`) so 50 TB S3 impact can be projected mathematically.
- **Fast parallel execution on Modal Sandboxes** via `snapshot_filesystem()` (start with a 5-incident smoke test, scale cleanly to 20–100 parallel sandboxes with configurable concurrency throttling).
- **Single-file local HTML Trace Viewer** + consolidated `traces.parquet` (DuckDB-queryable) optimized for manually reading trajectories and spotting patterns immediately.

### Non-Goals (Deferred for Later Phases)
- **Automated SQL-quality grading / benchmark leaderboards:** Primary analysis is manual reading of traces; ground-truth service/fault match is recorded as lightweight context metadata.
- **Cold S3 / Toxiproxy / noisy-neighbor cache-thrash testing:** Deferred until after baseline query patterns are understood.
- **Agent interventions (SRE semantic primitives, template-first views, speculative working sets):** Phase 1 is a **neutral observational baseline**; interventions follow after reading real traces.
- **Metrics table and PostgreSQL implementation in v1:** Strictly `logs` + `traces` on ClickHouse first; `DatabaseAdapter` keeps PostgreSQL drop-in clean.

### Anti-Goals (Failure Modes to Prevent Explicitly)
- **Data leakage:** No case folder names (`re2tt_ts-order-service_cpu_1`), fault labels, or `inject_time.txt` anywhere inside ClickHouse tables, database names, or the sandbox filesystem.
- **Dirty pre-incident baselines:** Stitching incidents back-to-back without padding so Incident $N-1$'s outage contaminates Incident $N$'s healthy baseline window.
- **Variant name leakage:** Exposing `logs_raw` vs. `logs_indexed` table names to the agent. Instead, both variants live in separate ClickHouse databases (`bench_raw` and `bench_indexed`) and expose identical table names `logs` and `traces`.
- **Prompt pollution:** Coaching `hasToken` or sort-key tricks in the neutral baseline prompt.
- **Over-engineered abstractions:** Every file stays short, direct, and readable end-to-end.

---

## 3. Constraints

- **Location:** `/Users/rohanarepally/code/agent-db-lab` (new git repository).
- **Runtime & tooling:** Python 3.12 managed by `uv` locally (avoids broken Homebrew `modal` Python 3.11 shim; uses existing `~/.modal.toml`).
- **Database engine mode:** Real `clickhouse-server` daemon running locally inside each Modal Sandbox (`localhost:8123`), **not** `clickhouse-local`, so `system.query_log`, `MergeTree`, GA `text` inverted indexes, and cross-turn caches behave faithfully.
- **LLM API:** Direct OpenAI Python SDK (`OPENAI_API_KEY` via Modal Secret), configurable `--model`, `parallel_tool_calls=True`.
- **Sandbox resources & rate-limit safety:** Pinned sandbox resources (4 vCPU, 4 GB RAM) and configurable Modal concurrency cap (`--max-concurrency`, default 5 for smoke tests, 10–20 for batches, up to 100).

---

## 4. Approaches Considered & Chosen

| Approach | Summary | Trade-offs | Decision |
|---|---|---|---|
| **A. Minimal Pure-Python Tool Loop (`run_sql`)** | ~120-line OpenAI API loop with neutral `run_sql`, `parallel_tool_calls=True`, and pluggable `AgentRunner` / `DatabaseAdapter`. | **Pros:** Cleanest scientific control, zero hidden prompt/compaction magic, exact `query_id` ↔ turn mapping, easy to read line-by-line, model-agnostic. **Cons:** Forces all exploration into SQL (no bash/Python post-filtering). | **Chosen for v1** |
| **B. `codex exec --json` + `AGENTS.md` + `ch-query` CLI** | Real Codex CLI inside each Modal Sandbox with `AGENTS.md`. | **Pros:** Hyper-realistic coding-agent behavior (bash/Python filtering). **Cons:** Hidden system prompt/compaction and bash post-processing confound pure DB query-pattern observation; OpenAI-only. | Deferred (pluggable later via `AgentRunner`) |

---

## 5. System Architecture & Components

### 5.1 Repository Layout

```text
/Users/rohanarepally/code/agent-db-lab/
├── pyproject.toml
├── README.md
├── docs/superpowers/specs/2026-12-17-agent-db-lab-design.md
├── src/agent_db_lab/
│   ├── cli.py              # Clean entrypoints: audit, build-dataset, build-snapshot, run, view
│   ├── models.py           # Plain dataclasses: Incident, QueryRecord, TurnRecord, RunTrace
│   ├── dataset.py          # Download RCAEval Train Ticket, Phase 0 audit, zero-leakage stitching
│   ├── db/
│   │   ├── base.py         # DatabaseAdapter Protocol (ClickHouse now, Postgres next)
│   │   └── clickhouse.py   # ClickHouse HTTP client, DDL schemas, system.query_log, EXPLAIN indexes=1
│   ├── agent/
│   │   ├── base.py         # AgentRunner Protocol
│   │   ├── prompts.py      # Neutral baseline prompt + optional hinted variant (pure data)
│   │   └── openai_loop.py  # Minimal OpenAI tool loop w/ parallel_tool_calls=True + timing/tokens
│   ├── analysis.py         # Index hit + predicate style, template ratio, window overlap, S3 projection
│   ├── modal_runner.py     # Build ClickHouse snapshot once + fan out Modal Sandboxes -> Volume
│   └── viewer.py           # Exports traces.parquet + single-file interactive HTML trace viewer
└── tests/
    ├── test_dataset.py     # Zero-leakage, timeline padding, incident manifest separation
    ├── test_clickhouse.py  # EXPLAIN indexes=1 parsing, DDL validity, telemetry extraction
    ├── test_analysis.py    # Predicate style, template uniqueness, window overlap, S3 projection
    ├── test_openai_loop.py # Parallel vs. sync tool execution, truncation, token & timing accounting
    └── test_viewer.py      # Parquet consolidation + HTML trace viewer generation
```

### 5.2 Phase 0 Audit & Zero-Leakage Stitching (`dataset.py`)
1. Download Train Ticket subsets (`re2tt_*` and `re3tt_*`) from `phamquiluan/RCAEval` on Hugging Face.
2. **Phase 0 Solvability Audit (`agent-db-lab audit`):** Inspects `RE3` and each `RE2` fault class (`cpu`, `mem`, `disk`, `socket`, `delay`, `loss`), printing log error-rate shifts and trace error/latency shifts before vs. after `inject_time`, and flags which incidents have observable clues in `logs` + `traces`.
3. **Zero-Leakage Continuous Timeline Stitching (`agent-db-lab build-dataset`):**
   - Loads **all** downloaded `re2tt_*` + `re3tt_*` logs and traces into the stitched corpus so ClickHouse always holds the full realistic ~27M-row background volume.
   - Shifts each case onto a clean synthetic timeline starting `2026-01-01 00:00:00 UTC` with a **2-hour empty gap** between adjacent cases so Incident $N-1$'s outage never bleeds into Incident $N$'s healthy pre-window.
   - Strips all folder names, fault labels, and case IDs from the Parquet tables (`logs`: `timestamp`, `container_name`, `message`; `traces`: `timestamp`, `trace_id`, `span_id`, `parent_span_id`, `service_name`, `duration_ms`, `status_code`, `method_name`).
   - Writes `incidents.json` (with `incident_id`, `alert_time = shifted_inject_time + 120s`, `window_start`, `window_end`, `observable_in_logs_traces`, ground-truth `service`, `fault_type`, `suite`) **strictly outside the sandbox**.

### 5.3 ClickHouse Variants & Snapshot Build (`db/clickhouse.py` + `modal_runner.py`)
Inside a one-time builder Modal Sandbox running `clickhouse-server` (latest stable ClickHouse with GA `text` index support):
1. Create two isolated databases exposing identical table names (`logs` and `traces`) so table names never leak the condition:
   - **`bench_raw`** (Naive Day-1 schema, no secondary indexes):
     - `logs`: `ENGINE = MergeTree() ORDER BY timestamp`
     - `traces`: `ENGINE = MergeTree() ORDER BY timestamp`
   - **`bench_indexed`** (Production-tuned, unconfounded schema):
     - `logs`: `ENGINE = MergeTree() ORDER BY (toStartOfHour(timestamp), container_name, timestamp)`
       - `INDEX ts_minmax timestamp TYPE minmax GRANULARITY 1` *(prevents time-only filters from pruning worse than `bench_raw`)*
       - `INDEX msg_text message TYPE text(tokenizer = splitByNonAlpha, preprocessor = lower(message)) GRANULARITY 1` *(case-folded GA `text` inverted index)*
     - `traces`: `ENGINE = MergeTree() ORDER BY (toStartOfHour(timestamp), service_name, timestamp)`
       - `INDEX ts_minmax timestamp TYPE minmax GRANULARITY 1`
       - `INDEX trace_id_bf trace_id TYPE bloom_filter GRANULARITY 1`
       - `INDEX status_set status_code TYPE set(100) GRANULARITY 1`
2. Keep production ClickHouse 26.2+ default (`use_text_index_like_evaluation_by_dictionary_scan = 1`) on `agent_ro` so we measure real ClickHouse behavior—while tracking explicitly in `analysis.py` whether the agent wrote `hasToken`/`hasAnyTokens` vs. `ILIKE` rescued by dictionary scan!
3. Load stitched Parquet into both databases, materialize indexes, run `OPTIMIZE TABLE ... FINAL`, record `total_table_bytes` and `total_granules` from `system.parts`, and verify `EXPLAIN indexes = 1` hits `msg_text` and `trace_id_bf`.
4. Create read-only user `agent_ro` (`readonly = 1`, `max_execution_time = 30`, `max_memory_usage = 2_500_000_000`) plus internal telemetry user for `system.query_log` / `EXPLAIN`.
5. Cleanly shut down `clickhouse-server` and call `sb.snapshot_filesystem(ttl=30 * 24 * 3600)`, saving `snapshot_image.object_id` locally in `.modal_snapshot.json`.

### 5.4 Minimal Neutral Agent Harness (`agent/openai_loop.py`)
- **Per-incident User Prompt (Bare `alert_time` Only):**
  > *"An incident was detected around `{alert_time}` UTC. Investigate the `logs` and `traces` tables to identify the root-cause service and what failed."*
  No explicit `[window_start, window_end]` bounds, no fault taxonomy list, no mention of 2-hour gaps.
- **Neutral Baseline System Prompt:** Gives the database engine (`ClickHouse`), the exact `SHOW CREATE TABLE` DDL for `logs` and `traces` in the active database (`bench_raw` or `bench_indexed`), and a single neutral `run_sql(query)` tool—with zero hints about `hasToken` or sort keys. (An optional `hinted` prompt variant is included in `prompts.py` for later A/B runs.)
- **Parallel Tool Calls (`parallel_tool_calls=True`):** If the model emits $k > 1$ `run_sql` calls in one turn, execute them concurrently via `ThreadPoolExecutor` and record `(turn_idx, call_idx_in_turn, batch_size=k)`.
- **Exact Telemetry Join:** Every `run_sql` passes a unique `query_id`. After execution + `SYSTEM FLUSH LOGS`, `ClickHouseAdapter` pulls the exact `system.query_log` row and runs `EXPLAIN indexes = 1` on the query.
- **Outputs:** Each sandbox writes `run_<run_id>.json` to a shared Modal Volume (`/results/<experiment_name>/`).

### 5.5 Derived Pattern Signals (`analysis.py`)
- **Index & Predicate Breakdown:**
  - `primary_key_used`, `secondary_index_used`, `selected_granules`, `total_granules`, `granule_selectivity`, `scan_fraction = read_bytes / total_table_bytes`.
  - `text_predicate_style`: `explicit_token_fn` (`hasToken`/`hasAnyTokens`/`hasAllTokens`), `like_ilike`, `regex_match`, or `none` — paired with `secondary_index_used` so you immediately distinguish *agent wrote `hasToken`* vs. *ClickHouse rescued `ILIKE` via dictionary scan* vs. *full scan*.
- **Query Intent Tagging:** `schema_probe`, `broad_text_search`, `aggregation`, `trace_lookup`, `context_window`, `other`.
- **Agentic Speculation / Redundancy Signals:**
  - `window_overlap_prev`: whether Turn $t$ hits the same table and an overlapping time range as Turn $t-1$.
  - `unique_template_ratio`: normalizes numbers/UUIDs/IPs/hex strings in returned log rows to detect `DUPE FLOOD` (`< 20%` unique on $\ge 10$ rows).
- **Analytical 50 TB S3 Projection:** `projected_cold_scan_gb = scan_fraction * 3000.0` (50 TB raw $\approx$ 3 TB compressed ClickHouse table).

### 5.6 Single-File HTML Trace Viewer (`viewer.py`)
Consolidates all JSON run files into `traces.parquet` (queryable in 1s with DuckDB) and builds a self-contained `report.html` (no web server required):
- **Summary View:** Filterable/sortable table of runs with LLM vs. DB wall-time bar, `Sync / Parallel` query counts, `Total GB Read`, `Index Hit %`, `0-Row` count, `Tokens`, and top-level aggregate cards.
- **Deep Trace Reader (click any run):** Turn 1…N cards with parallel batch grouping (`PARALLEL ×3` vs `SYNC`), assistant reasoning text, formatted SQL, warning pills (`INDEX MISS`, `FULL SCAN`, `0 ROWS`, `DUPE FLOOD`, `RE-SCAN`, `SQL ERROR`, `LIKE RESCUED`), `system.query_log` telemetry strip, collapsible `EXPLAIN indexes = 1`, and collapsible preview of the first 15 rows shown to the agent.

---

## 6. Design Calls Settled (From Builder Review)

1. **ClickHouse 26.2+ GA `text` index realism:** Enabled `preprocessor = lower(message)` and kept default `use_text_index_like_evaluation_by_dictionary_scan = 1`, while tracking `text_predicate_style` separately from `secondary_index_used` in `analysis.py`.
2. **Unconfounded paired schemas across both `logs` and `traces`:** Both `bench_raw` and `bench_indexed` expose plain `logs` and `traces`; `bench_indexed` uses `ORDER BY (toStartOfHour(timestamp), container_name/service_name, timestamp)` + `minmax` on `timestamp` so pure time-range filters never prune worse than `bench_raw`, plus `bloom_filter` on `traces.trace_id` and `set(100)` on `traces.status_code`.
3. **Default LLM model:** OpenAI SDK with configurable `--model` (default `gpt-4.1` / overridable to `gpt-5` or `o4-mini` via CLI flag).
4. **Smoke-test first:** Default `run` targets 5 observable incidents × 1 variant (`--max-concurrency 5`) before scaling to larger batches.
