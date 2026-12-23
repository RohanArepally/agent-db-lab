"""Strict zero-partial-credit SRE diagnosis grading and unbiased pass@k / pass^k estimators.

Implements standard agent reliability metrics:
- ``pass@1``: average single-trial success rate (``c / n``).
- ``pass@k`` (Codex / HumanEval): unbiased probability at least 1 of ``k`` trials succeeds:
  ``1 - comb(n - c, k) / comb(n, k)``.
- ``pass^k`` (tau-bench / Sierra): unbiased probability *all* ``k`` independent trials succeed:
  ``comb(c, k) / comb(n, k)``.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass

from agent_db_lab.models import RunTrace

SERVICE_NAME_RE = re.compile(r"\bts-[a-z0-9-]+-(?:service|mongo|dashboard)\b", re.IGNORECASE)


@dataclass(frozen=True)
class GradeResult:
    """Strict pass/fail verdict for one ``RunTrace`` (no partial credit)."""

    incident_id: str
    run_id: str
    seed: int
    passed: bool
    service_ok: bool
    mechanism_ok: bool
    primary_service_named: str | None
    reason: str


def unbiased_pass_at_k(n: int, c: int, k: int) -> float:
    """Unbiased estimator of ``pass@k`` (at least 1 of ``k`` independent trials passes)."""
    if n < k or k <= 0:
        raise ValueError(f"Need n >= k > 0, got n={n}, k={k}")
    if c <= 0:
        return 0.0
    if n - c < k:
        return 1.0
    return 1.0 - (math.comb(n - c, k) / math.comb(n, k))


def unbiased_pass_hat_k(n: int, c: int, k: int) -> float:
    """Unbiased estimator of ``pass^k`` (all ``k`` independent trials pass, tau-bench)."""
    if n < k or k <= 0:
        raise ValueError(f"Need n >= k > 0, got n={n}, k={k}")
    if c < k:
        return 0.0
    return math.comb(c, k) / math.comb(n, k)


def _strip_reasoning_summary(text: str) -> str:
    """Drop leading ``[reasoning summary]`` block(s) so grading inspects only the final answer."""
    stripped = text.strip()
    while stripped.startswith("[reasoning summary]"):
        parts = stripped.split("\n\n")
        if len(parts) < 2:
            return stripped
        header_lines = parts[0].splitlines()
        # OpenAI Responses API reasoning summaries commonly format as:
        # "[reasoning summary]\n**Heading**\n\n<summary body>\n\n<visible answer>"
        if len(header_lines) == 2 and header_lines[1].strip().startswith("**") and len(parts) >= 3:
            stripped = "\n\n".join(parts[2:]).strip()
        else:
            stripped = "\n\n".join(parts[1:]).strip()
    return stripped


def _extract_primary_service(answer: str) -> str | None:
    """Extract the primary root-cause service named in the opening diagnosis sentence/paragraph."""
    first_para = answer.split("\n\n", 1)[0]
    matches = SERVICE_NAME_RE.findall(first_para)
    if matches:
        return str(matches[0]).lower()
    all_matches = SERVICE_NAME_RE.findall(answer[:400])
    return str(all_matches[0]).lower() if all_matches else None


ABSTENTION_RE = re.compile(
    r"(does not establish (?:a |the )?root[- ]cause|no root[- ]cause service|"
    r"couldn['’]t verify (?:a |the )?root[- ]cause|could not (?:confirm|verify|establish) (?:a |the )?root[- ]cause)",
    re.IGNORECASE,
)


def grade_strict(trace: RunTrace) -> GradeResult:
    """Apply a strict zero-partial-credit rubric requiring BOTH root-cause service AND fault mechanism."""
    answer = _strip_reasoning_summary(trace.final_response or "")
    low = answer.lower()
    gt_svc = trace.ground_truth_service.lower()
    gt_fault = trace.ground_truth_fault.lower()
    inc_id = trace.incident_id

    if not answer or answer.startswith("[max_turns="):
        return GradeResult(inc_id, trace.run_id, trace.seed, False, False, False, None, "no final diagnosis")

    first_para = answer.split("\n\n", 1)[0]
    first_para_low = first_para.lower()
    if ABSTENTION_RE.search(first_para):
        return GradeResult(inc_id, trace.run_id, trace.seed, False, False, False, None, "abstained on root cause")

    primary_svc = _extract_primary_service(answer)
    # Require the ground-truth service to be named as the primary culprit in the opening paragraph
    service_ok = primary_svc == gt_svc or (
        gt_svc in first_para_low and primary_svc in {gt_svc, gt_svc.replace("-service", "-mongo")}
    )

    if inc_id == "inc_018":
        # GT: ts-order-service CPU saturation -> latency degradation on order lookups (NOT inside-payment)
        blamed_red_herring = primary_svc == "ts-inside-payment-service"
        service_ok = service_ok and not blamed_red_herring
        mechanism_ok = bool(
            re.search(
                r"\b(slow|latency|degrad|cpu|duration|p95|p50|median|spike|delay)\b",
                low,
            )
            and re.search(
                r"(orderrepository|orderservice|order/tickets|findbyaccountid|findbytraveldate|order lookup|order-service|sold-ticket|sold ticket|ticket-availability)",
                low,
            )
        )
        reason = (
            "blamed red-herring ts-inside-payment-service"
            if blamed_red_herring
            else ("ok" if service_ok and mechanism_ok else "missing order-service latency/CPU mechanism")
        )
    elif inc_id == "inc_057":
        # GT: ts-train-service delay (+200ms MongoDB find ts.trainType)
        mechanism_ok = bool(
            re.search(r"(traintype|train-mongo|mongodb|mongo|200\s*ms|201|405|latency|delay|slow)", low)
            and re.search(r"(traintype|mongo|trains/\{|train-details|train lookup|train-type)", low)
        )
        reason = "ok" if service_ok and mechanism_ok else "missing ts-train-service MongoDB delay mechanism"
    elif inc_id in {"inc_090", "inc_091", "inc_094", "inc_095"}:
        # GT: ts-auth-service f1/f2 (post-restart silent login failure despite HTTP 200 / 75B empty token)
        # Explicitly FAILS restart/503-only answers!
        mechanism_ok = bool(
            re.search(
                r"(password as (?:the )?username|password.{0,30}username|numeric.{0,25}username|"
                r"findbyusername|75[- ]byte|shrank.{0,20}75|reject(?:ed|ing)? valid login|"
                r"no token|not issu(?:e|ing).{0,20}token|without.{0,20}token|stopped issuing|"
                r"authentication.{0,30}fail.{0,40}200|http 200.{0,50}(?:fail|reject|no token|75|mask|broken)|"
                r"did not recover.{0,30}after|failing at the application level)",
                low,
            )
        )
        reason = (
            "ok"
            if service_ok and mechanism_ok
            else "stopped at restart/503s (missed post-restart auth/login regression)"
        )
    elif inc_id in {"inc_098", "inc_099"}:
        # GT: ts-auth-service f3 (nullUSER TOKEN / malformed JWT generation)
        mechanism_ok = bool(
            re.search(
                r"(nulluser token|malformedjwt|malformed jwt|valid jwt|usable jwt|invalid jwt|null.{0,15}token)", low
            )
        )
        reason = "ok" if service_ok and mechanism_ok else "missing null/malformed JWT mechanism"
    elif inc_id in {"inc_102", "inc_103"}:
        # GT: ts-auth-service f4 (post-restart HTTP 200 with 0-byte empty response body)
        # Explicitly FAILS restart/503-only answers!
        mechanism_ok = bool(
            re.search(
                r"(empty response body|zero body byte|zero-byte|0[- ]byte|empty body|login payload|not receive.{0,25}payload)",
                low,
            )
        )
        reason = (
            "ok"
            if service_ok and mechanism_ok
            else "stopped at restart/503s (missed post-restart 0-byte HTTP 200 login body)"
        )
    elif inc_id in {"inc_105", "inc_108", "inc_114"}:
        # GT: ts-route-service f1/f2/f3 (JVM startup crash loading /tmp/opentelemetry-javaagent.jar)
        # Explicitly FAILS restart/503-only answers!
        mechanism_ok = bool(
            re.search(
                r"(opentelemetry-javaagent|javaagent\.jar|jar manifest|error opening zip|"
                r"agent library failed|initialization of vm|java agent)",
                low,
            )
        )
        reason = "ok" if service_ok and mechanism_ok else "stopped at restart/503s (missed OTel Java agent JAR crash)"
    elif inc_id == "inc_118":
        # GT: ts-route-service f4 (clean pod restart w/ otel 2.0.0; only observable log/trace signal is 75s restart 503->500 cascade)
        mechanism_ok = bool(re.search(r"(restart|shut ?down|unavailable|503|offline|route lookup)", low))
        reason = "ok" if service_ok and mechanism_ok else "missing ts-route-service restart/503 outage"
    elif gt_fault in {"cpu", "delay", "disk", "loss", "mem", "socket"}:
        # General re2tt resource-fault rubric: must name ground-truth service AND observed degradation/socket/latency symptom
        mechanism_ok = bool(
            re.search(
                r"(slow|latency|degrad|delay|spike|p95|p99|p50|median|duration|socket|connection|prematurely|timeout|500|cpu|disk|memory|oom)",
                low,
            )
        )
        reason = (
            "ok"
            if service_ok and mechanism_ok
            else (
                f"blamed wrong service {primary_svc}"
                if not service_ok
                else f"missing observed {gt_fault} degradation symptom"
            )
        )
    else:
        mechanism_ok = gt_fault in low
        reason = "ok" if service_ok and mechanism_ok else "generic rubric miss"

    passed = service_ok and mechanism_ok
    return GradeResult(
        incident_id=inc_id,
        run_id=trace.run_id,
        seed=trace.seed,
        passed=passed,
        service_ok=service_ok,
        mechanism_ok=mechanism_ok,
        primary_service_named=primary_svc,
        reason=reason,
    )


def summarize_pass_metrics(grades: list[GradeResult], ks: tuple[int, ...] = (1, 3, 5)) -> dict[str, object]:
    """Compute per-incident and macro-averaged ``pass@1``, ``pass@k``, and ``pass^k``."""
    by_inc: dict[str, list[GradeResult]] = defaultdict(list)
    for g in grades:
        by_inc[g.incident_id].append(g)

    per_incident: dict[str, dict[str, float | int]] = {}
    for inc_id, items in sorted(by_inc.items()):
        n = len(items)
        c = sum(1 for item in items if item.passed)
        row: dict[str, float | int] = {"n": n, "passes": c, "pass@1": round(c / n, 4)}
        for k in ks:
            if k > 1 and n >= k:
                row[f"pass@{k}"] = round(unbiased_pass_at_k(n, c, k), 4)
                row[f"pass^{k}"] = round(unbiased_pass_hat_k(n, c, k), 4)
        per_incident[inc_id] = row

    macro: dict[str, float] = {}
    if per_incident:
        macro["pass@1"] = round(sum(float(v["pass@1"]) for v in per_incident.values()) / len(per_incident), 4)
        for k in ks:
            if k > 1 and all(f"pass@{k}" in v for v in per_incident.values()):
                macro[f"pass@{k}"] = round(
                    sum(float(v[f"pass@{k}"]) for v in per_incident.values()) / len(per_incident),
                    4,
                )
                macro[f"pass^{k}"] = round(
                    sum(float(v[f"pass^{k}"]) for v in per_incident.values()) / len(per_incident),
                    4,
                )

    return {"macro": macro, "per_incident": per_incident}
