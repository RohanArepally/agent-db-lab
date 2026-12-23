"""Command-line entrypoints for auditing, dataset building, Modal runs, and trace viewing."""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

from agent_db_lab.agent.openai_loop import DEFAULT_MODEL, DEFAULT_REASONING_EFFORT, OpenAIToolLoopRunner
from agent_db_lab.contention import run_modal_contention_replay
from agent_db_lab.dataset import audit_case, discover_case_dirs, download_rcaeval, stitch_dataset
from agent_db_lab.db.clickhouse import ClickHouseAdapter, ClickHouseConfig
from agent_db_lab.modal_runner import (
    RunJob,
    build_agent_native_snapshot,
    build_clickhouse_snapshot,
    download_modal_results,
    run_modal_experiment,
)
from agent_db_lab.models import Incident
from agent_db_lab.viewer import (
    DEFAULT_FEATURED_RUN_ID,
    DEFAULT_PUBLISHED_EXPERIMENTS,
    build_html_report,
    build_static_site,
    export_traces_parquet,
    load_run_traces,
)


def _load_incidents(manifest_path: Path) -> list[Incident]:
    """Read ``incidents.json`` created by ``build-dataset``."""
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    return [Incident.from_dict(item) for item in raw]


def _select_incidents(
    incidents: list[Incident],
    *,
    limit: int,
    only_observable: bool,
    suites: list[str] | None,
) -> list[Incident]:
    """Select a stratified, diverse slice across ``(suite, fault_type, service)``.

    Avoids the alphabetical bias where the first N incidents all belong to the
    same suite and microservice (e.g. 5 consecutive ``ts-auth-service`` cases).
    """
    selected = incidents
    if only_observable:
        selected = [inc for inc in selected if inc.observable_in_logs_traces]
    if suites:
        suite_set = {s.lower() for s in suites}
        selected = [inc for inc in selected if inc.suite.lower() in suite_set]

    if limit <= 0 or len(selected) <= limit:
        return selected[:limit]

    # Round-robin across (suite, fault) buckets, preferring unseen services first
    # Order re3tt (code/stack-trace faults) alongside re2tt so small smoke tests cover both.
    buckets: dict[tuple[str, str], list[Incident]] = defaultdict(list)
    for inc in selected:
        buckets[(inc.suite, inc.ground_truth_fault)].append(inc)

    # Interleave suites (re3tt, re2tt, ...) so small limits always include both suites
    suite_keys = sorted(buckets.keys(), key=lambda pair: (0 if pair[0].startswith("re3") else 1, pair[1], pair[0]))
    re3_keys = [k for k in suite_keys if k[0].startswith("re3")]
    other_keys = [k for k in suite_keys if not k[0].startswith("re3")]
    ordered_keys: list[tuple[str, str]] = []
    for i in range(max(len(re3_keys), len(other_keys))):
        if i < len(re3_keys):
            ordered_keys.append(re3_keys[i])
        if i < len(other_keys):
            ordered_keys.append(other_keys[i])

    picked: list[Incident] = []
    seen_services: set[str] = set()
    while len(picked) < limit and any(buckets[k] for k in ordered_keys):
        for key in ordered_keys:
            if len(picked) >= limit or not buckets[key]:
                continue
            queue = buckets[key]
            unseen_idx = next(
                (idx for idx, item in enumerate(queue) if item.ground_truth_service not in seen_services),
                0,
            )
            chosen = queue.pop(unseen_idx)
            picked.append(chosen)
            seen_services.add(chosen.ground_truth_service)
    return picked


def _cmd_audit(args: argparse.Namespace) -> None:
    """Phase 0 solvability audit across downloaded RCAEval Train Ticket cases."""
    raw_dir = Path(args.raw_dir)
    suites = tuple(args.suites)
    if args.download:
        print(f"Downloading RCAEval suites {suites} into {raw_dir}...", file=sys.stderr)
        download_rcaeval(raw_dir, suites=suites)

    cases = discover_case_dirs(raw_dir, suites=suites)
    if not cases:
        raise SystemExit(f"No cases found under {raw_dir}. Re-run with --download.")
    if args.max_cases:
        cases = cases[: args.max_cases]

    grouped: dict[tuple[str, str], list[bool]] = defaultdict(list)
    print(f"Auditing {len(cases)} cases for log/trace signal...\n")
    for case_dir in cases:
        res = audit_case(case_dir)
        grouped[(res.suite, res.fault)].append(res.observable_in_logs_traces)
        marker = "OK  " if res.observable_in_logs_traces else "WEAK"
        print(f"[{marker}] {res.source_case:<42} logs={res.log_rows:>7} traces={res.trace_rows:>7}  {res.notes}")

    print("\nSummary by (suite, fault):")
    for (suite, fault), flags in sorted(grouped.items()):
        ok = sum(flags)
        print(f"  {suite:<8} {fault:<10} observable={ok}/{len(flags)}")


def _cmd_build_dataset(args: argparse.Namespace) -> None:
    """Download (if requested) and stitch a zero-leakage continuous Parquet corpus."""
    raw_dir = Path(args.raw_dir)
    output_dir = Path(args.output_dir)
    suites = tuple(args.suites)
    if args.download:
        download_rcaeval(raw_dir, suites=suites)

    incidents = stitch_dataset(
        raw_dir=raw_dir,
        output_dir=output_dir,
        suites=suites,
        gap_seconds=args.gap_seconds,
        max_cases=args.max_cases,
    )
    observable = sum(1 for inc in incidents if inc.observable_in_logs_traces)
    print(
        f"Stitched {len(incidents)} incidents ({observable} observable in logs/traces) -> {output_dir}\n"
        f"  Data for ClickHouse: {output_dir / 'stitched'}\n"
        f"  Private manifest:    {output_dir / 'incidents.json'} (keep outside sandboxes)"
    )


def _cmd_build_snapshot(args: argparse.Namespace) -> None:
    """Upload stitched Parquet and build the reusable Modal ClickHouse snapshot."""
    meta = build_clickhouse_snapshot(
        stitched_dir=Path(args.stitched_dir),
        snapshot_meta_path=Path(args.snapshot_file),
        skip_upload=args.skip_upload,
    )
    print(f"Snapshot ready: {meta['snapshot_image_id']} (ClickHouse {meta['clickhouse_version']})")


def _cmd_build_agent_native_snapshot(args: argparse.Namespace) -> None:
    """Fork the existing snapshot into an ``agent_native`` ClickHouse snapshot (no ``bench_raw``)."""
    base_meta = json.loads(Path(args.base_snapshot_file).read_text(encoding="utf-8"))
    meta = build_agent_native_snapshot(
        base_snapshot_id=str(base_meta["snapshot_image_id"]),
        snapshot_meta_path=Path(args.snapshot_file),
    )
    print(f"Agent-native snapshot ready: {meta['snapshot_image_id']} (ClickHouse {meta['clickhouse_version']})")


def _cmd_run_modal(args: argparse.Namespace) -> None:
    """Fan out parallel ClickHouse + OpenAI agent trials across Modal Sandboxes."""
    snapshot_meta = json.loads(Path(args.snapshot_file).read_text(encoding="utf-8"))
    snapshot_image_id = str(snapshot_meta["snapshot_image_id"])

    incidents = _load_incidents(Path(args.manifest))
    if args.incident_ids:
        wanted = set(args.incident_ids)
        chosen = [inc for inc in incidents if inc.incident_id in wanted]
    else:
        chosen = _select_incidents(
            incidents,
            limit=args.limit,
            only_observable=not args.include_unobservable,
            suites=args.suites,
        )
    if not chosen:
        raise SystemExit("No incidents matched the selection filters.")

    max_mem_bytes = int(args.max_memory_mb * 1_000_000) if args.max_memory_mb else 2_500_000_000
    jobs = [
        RunJob(
            incident=inc,
            experiment_name=args.experiment,
            schema_variant=schema_variant,
            prompt_variant=prompt_variant,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
            seed=seed,
            max_turns=args.max_turns,
            runner_mode=args.runner,
            max_memory_usage_bytes=max_mem_bytes,
            max_rows_to_read=args.max_rows_to_read,
            enable_observability_primitives=args.enable_observability_primitives,
        )
        for inc in chosen
        for schema_variant in args.schema_variants
        for prompt_variant in args.prompt_variants
        for seed in range(args.seeds)
    ]

    src_root = Path(__file__).resolve().parent.parent
    print(
        f"Launching {len(jobs)} isolated Modal sandboxes (max_concurrency={args.max_concurrency}, "
        f"model={args.model}, runner={args.runner}, experiment={args.experiment})...",
        file=sys.stderr,
    )
    completed = run_modal_experiment(
        jobs=jobs,
        snapshot_image_id=snapshot_image_id,
        src_root=src_root,
        openai_secret_name=args.openai_secret,
        max_concurrency=args.max_concurrency,
        skip_existing=args.skip_existing,
    )
    print(f"Finished {len(completed)} runs. Run `agent-db-lab view --experiment {args.experiment} --pull-modal` next.")


def _cmd_run_local(args: argparse.Namespace) -> None:
    """Run one or more agent trials directly against a local ClickHouse HTTP endpoint."""
    incidents = _load_incidents(Path(args.manifest))
    if args.incident_ids:
        wanted = set(args.incident_ids)
        chosen = [inc for inc in incidents if inc.incident_id in wanted]
    else:
        chosen = _select_incidents(
            incidents,
            limit=args.limit,
            only_observable=not args.include_unobservable,
            suites=args.suites,
        )
    if not chosen:
        raise SystemExit("No incidents matched the selection filters.")

    out_dir = Path(args.results_dir) / args.experiment
    out_dir.mkdir(parents=True, exist_ok=True)
    runner = OpenAIToolLoopRunner(
        model=args.model,
        reasoning_effort=args.reasoning_effort,
        max_turns=args.max_turns,
    )

    for inc in chosen:
        for schema_variant in args.schema_variants:
            for prompt_variant in args.prompt_variants:
                adapter = ClickHouseAdapter(ClickHouseConfig(url=args.clickhouse_url, schema_variant=schema_variant))
                try:
                    trace = runner.run(
                        incident=inc,
                        db=adapter,
                        experiment_name=args.experiment,
                        schema_variant=schema_variant,
                        prompt_variant=prompt_variant,
                        seed=0,
                    )
                finally:
                    adapter.close()
                out_file = out_dir / f"run_{trace.run_id}.json"
                out_file.write_text(json.dumps(trace.to_dict(), indent=2), encoding="utf-8")
                print(f"Saved {out_file} ({len(trace.all_queries())} queries, {trace.total_wall_ms / 1000:.1f}s)")


def _cmd_replay_contention(args: argparse.Namespace) -> None:
    """Replay recorded agent SQL batches concurrently against one ClickHouse Modal Sandbox."""
    snapshot_meta = json.loads(Path(args.snapshot_file).read_text(encoding="utf-8"))
    snapshot_image_id = str(snapshot_meta["snapshot_image_id"])
    output_path = Path(args.output)
    data = run_modal_contention_replay(
        experiment_dir=Path(args.source_experiment_dir),
        snapshot_image_id=snapshot_image_id,
        output_path=output_path,
        schema_variant=args.schema_variant,
        cpu=args.cpu,
        memory_mb=args.memory_mb,
        max_concurrent_queries=args.max_concurrent_queries,
    )
    print(
        f"Saved contention replay ({len(data['records'])} queries across {len(data['stages'])} stages) -> {output_path}"
    )


def _cmd_view(args: argparse.Namespace) -> None:
    """Pull results (optional), export ``traces.parquet``, and generate ``report.html``."""
    results_root = Path(args.results_dir)
    if args.pull_modal:
        exp_dir = download_modal_results(args.experiment, results_root)
    else:
        exp_dir = results_root / args.experiment

    traces = load_run_traces(exp_dir)
    if not traces:
        raise SystemExit(f"No run_*.json traces found in {exp_dir}")

    parquet_path = exp_dir / "traces.parquet"
    html_path = exp_dir / "report.html"
    export_traces_parquet(traces, parquet_path)
    build_html_report(traces, html_path)
    print(f"Loaded {len(traces)} runs.\n  Parquet: {parquet_path}\n  Viewer:  {html_path}")


def _cmd_build_site(args: argparse.Namespace) -> None:
    """Build the static GitHub Pages trace viewer bundle under ``--output-dir``."""
    results_root = Path(args.results_dir)
    exp_names = args.experiments or list(DEFAULT_PUBLISHED_EXPERIMENTS)
    exp_dirs = [results_root / name for name in exp_names]
    missing = [str(p) for p in exp_dirs if not p.exists()]
    if missing:
        raise SystemExit(f"Experiment directories not found: {', '.join(missing)}")

    summary = build_static_site(
        exp_dirs,
        Path(args.output_dir),
        featured_run_id=args.featured_run_id or None,
    )
    print(
        f"Built static trace viewer site in {summary['output_dir']} "
        f"({summary['runs']} runs across {summary['experiments']} setups / {summary['incidents']} incidents)."
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="agent-db-lab",
        description="Observe how LLM agents query ClickHouse on real SRE log and trace incidents.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_audit = sub.add_parser("audit", help="Phase 0: inspect RCAEval cases for log/trace solvability.")
    p_audit.add_argument("--raw-dir", default="data/raw")
    p_audit.add_argument("--suites", nargs="+", default=["re2tt", "re3tt"])
    p_audit.add_argument("--download", action="store_true")
    p_audit.add_argument("--max-cases", type=int, default=None)
    p_audit.set_defaults(func=_cmd_audit)

    p_build = sub.add_parser("build-dataset", help="Stitch zero-leakage logs/traces Parquet + incidents.json.")
    p_build.add_argument("--raw-dir", default="data/raw")
    p_build.add_argument("--output-dir", default="data/processed")
    p_build.add_argument("--suites", nargs="+", default=["re2tt", "re3tt"])
    p_build.add_argument("--gap-seconds", type=int, default=7200)
    p_build.add_argument("--max-cases", type=int, default=None)
    p_build.add_argument("--download", action="store_true")
    p_build.set_defaults(func=_cmd_build_dataset)

    p_snap = sub.add_parser("build-snapshot", help="Build reusable Modal ClickHouse filesystem snapshot.")
    p_snap.add_argument("--stitched-dir", default="data/processed/stitched")
    p_snap.add_argument("--snapshot-file", default=".modal_snapshot.json")
    p_snap.add_argument(
        "--skip-upload",
        action="store_true",
        help="Reuse Parquet files already uploaded to the Modal data Volume.",
    )
    p_snap.set_defaults(func=_cmd_build_snapshot)

    p_an_snap = sub.add_parser(
        "build-agent-native-snapshot",
        help="Fork base snapshot into agent_native ClickHouse snapshot (msg_text_lower, traces_1m, catalog comments).",
    )
    p_an_snap.add_argument("--base-snapshot-file", default=".modal_snapshot.json")
    p_an_snap.add_argument("--snapshot-file", default=".modal_snapshot_agent_native.json")
    p_an_snap.set_defaults(func=_cmd_build_agent_native_snapshot)

    p_run = sub.add_parser("run-modal", help="Run parallel agent trials inside Modal Sandboxes.")
    p_run.add_argument("--experiment", default="smoke_v1")
    p_run.add_argument("--manifest", default="data/processed/incidents.json")
    p_run.add_argument("--snapshot-file", default=".modal_snapshot.json")
    p_run.add_argument("--model", default=DEFAULT_MODEL)
    p_run.add_argument(
        "--reasoning-effort",
        default=DEFAULT_REASONING_EFFORT,
        choices=["none", "low", "medium", "high", "xhigh", "max"],
    )
    p_run.add_argument(
        "--schema-variants",
        nargs="+",
        default=["indexed"],
        choices=["raw", "indexed", "indexed_commented", "agent_native"],
    )
    p_run.add_argument("--prompt-variants", nargs="+", default=["neutral"], choices=["neutral", "hinted"])
    p_run.add_argument(
        "--runner",
        default="mcp_clickhouse",
        choices=["run_sql", "mcp_clickhouse"],
        help="Tool interface: official `mcp-clickhouse` over stdio (default), or legacy custom `run_sql`.",
    )
    p_run.add_argument(
        "--enable-observability-primitives",
        action="store_true",
        help="Arm 2: expose generic diff_latency_ratio + diff_log_templates MCP tools alongside raw SQL.",
    )
    p_run.add_argument("--suites", nargs="+", default=None)
    p_run.add_argument("--limit", type=int, default=5)
    p_run.add_argument("--seeds", type=int, default=1)
    p_run.add_argument("--max-turns", type=int, default=20)
    p_run.add_argument("--max-concurrency", type=int, default=5)
    p_run.add_argument("--max-memory-mb", type=float, default=None, help="Per-query ClickHouse max_memory_usage (MB).")
    p_run.add_argument(
        "--max-rows-to-read",
        type=int,
        default=None,
        help="Per-query ClickHouse max_rows_to_read cap (read_overflow_mode=throw).",
    )
    p_run.add_argument("--incident-ids", nargs="+", default=None, help="Run only specific incident IDs (e.g. inc_018).")
    p_run.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip (incident, schema, prompt, seed) trials already saved on the Modal Results Volume.",
    )
    p_run.add_argument("--openai-secret", default="openai-secret")
    p_run.add_argument("--include-unobservable", action="store_true")
    p_run.set_defaults(func=_cmd_run_modal)

    p_local = sub.add_parser("run-local", help="Run trials against a local ClickHouse HTTP endpoint.")
    p_local.add_argument("--experiment", default="local_smoke")
    p_local.add_argument("--manifest", default="data/processed/incidents.json")
    p_local.add_argument("--results-dir", default="results")
    p_local.add_argument("--clickhouse-url", default="http://127.0.0.1:8123")
    p_local.add_argument("--model", default=DEFAULT_MODEL)
    p_local.add_argument(
        "--reasoning-effort",
        default=DEFAULT_REASONING_EFFORT,
        choices=["none", "low", "medium", "high", "xhigh", "max"],
    )
    p_local.add_argument("--schema-variants", nargs="+", default=["raw"], choices=["raw", "indexed"])
    p_local.add_argument("--prompt-variants", nargs="+", default=["neutral"], choices=["neutral", "hinted"])
    p_local.add_argument("--suites", nargs="+", default=None)
    p_local.add_argument("--limit", type=int, default=3)
    p_local.add_argument("--max-turns", type=int, default=20)
    p_local.add_argument("--include-unobservable", action="store_true")
    p_local.set_defaults(func=_cmd_run_local)

    p_view = sub.add_parser("view", help="Export traces.parquet and generate single-file report.html.")
    p_view.add_argument("--experiment", default="smoke_v1")
    p_view.add_argument("--results-dir", default="results")
    p_view.add_argument("--pull-modal", action="store_true")
    p_view.set_defaults(func=_cmd_view)

    p_site = sub.add_parser("build-site", help="Build static lazy-loaded trace viewer site (e.g. for GitHub Pages).")
    p_site.add_argument("--results-dir", default="results")
    p_site.add_argument("--experiments", nargs="+", default=None)
    p_site.add_argument("--output-dir", default="docs")
    p_site.add_argument("--featured-run-id", default=DEFAULT_FEATURED_RUN_ID)
    p_site.set_defaults(func=_cmd_build_site)

    p_rep = sub.add_parser("replay-contention", help="Replay real captured agent batches concurrently on Modal.")
    p_rep.add_argument("--source-experiment-dir", default="results/smoke_v3_mcp_gpt62")
    p_rep.add_argument("--snapshot-file", default=".modal_snapshot.json")
    p_rep.add_argument("--schema-variant", default="indexed", choices=["raw", "indexed"])
    p_rep.add_argument("--cpu", type=float, default=4.0)
    p_rep.add_argument("--memory-mb", type=int, default=4096)
    p_rep.add_argument("--max-concurrent-queries", type=int, default=100)
    p_rep.add_argument("--output", default="results/stress_contention_replay/contention_report.json")
    p_rep.set_defaults(func=_cmd_replay_contention)

    return parser


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
