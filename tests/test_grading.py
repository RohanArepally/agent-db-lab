"""Unit tests for strict zero-partial-credit grading and pass@k / pass^k math."""

from __future__ import annotations

from pathlib import Path

from agent_db_lab.grading import (
    _strip_reasoning_summary,
    grade_strict,
    summarize_pass_metrics,
    unbiased_pass_at_k,
    unbiased_pass_hat_k,
)
from agent_db_lab.viewer import load_run_traces


def test_strip_reasoning_summary_handles_bold_heading_and_body() -> None:
    raw = (
        "[reasoning summary]\n**Investigating anomalies**\n\n"
        "I'm thinking about ts-inside-payment-service vs ts-order-service.\n\n"
        "**Most likely root-cause service: `ts-order-service`.** Latency regressed."
    )
    assert _strip_reasoning_summary(raw).startswith("**Most likely root-cause service: `ts-order-service`.**")


def test_unbiased_pass_at_k_and_pass_hat_k_math() -> None:
    # n=10, c=8: pass@1=0.8, pass^3 = C(8,3)/C(10,3) = 56/120 = 0.4667, pass@3 = 1 - C(2,3)/C(10,3) = 1.0
    assert abs(unbiased_pass_hat_k(10, 8, 3) - (56 / 120)) < 1e-9
    assert unbiased_pass_at_k(10, 8, 3) == 1.0
    # n=10, c=2: pass^3 = 0.0, pass@3 = 1 - C(8,3)/C(10,3) = 1 - 56/120 = 64/120
    assert unbiased_pass_hat_k(10, 2, 3) == 0.0
    assert abs(unbiased_pass_at_k(10, 2, 3) - (64 / 120)) < 1e-9
    # Edge cases: c=0 and c=n
    assert unbiased_pass_at_k(5, 0, 3) == 0.0
    assert unbiased_pass_hat_k(5, 5, 3) == 1.0


def test_strict_grader_matches_all_24_manually_audited_runs() -> None:
    expected = {
        "smoke_v2_gpt62": 9,  # 5/5 indexed + 4/5 raw (inc_018 raw failed)
        "smoke_v3_mcp_gpt62": 7,  # 4/5 indexed (inc_090 failed) + 3/5 raw (inc_018 + inc_108 failed)
        "stress_oom_15mb": 1,  # inc_057 passed, inc_018 failed
        "stress_rowcap_150k": 1,  # inc_057 passed, inc_018 failed
        "breadth20_mcp_unconstrained": 47,  # 60 manually audited paired breadth runs (52/60 service-only)
        "breadth20_mcp_oom15mb": 45,  # 60 manually audited paired breadth runs (50/60 service-only)
    }
    for exp_name, want_passes in expected.items():
        exp_dir = Path("results") / exp_name
        if not exp_dir.exists():
            continue
        traces = load_run_traces(exp_dir)
        grades = [grade_strict(t) for t in traces]
        got_passes = sum(1 for g in grades if g.passed)
        assert got_passes == want_passes, f"{exp_name}: got {got_passes}, want {want_passes}: {grades}"
        summary = summarize_pass_metrics(grades, ks=(1,))
        assert "macro" in summary
