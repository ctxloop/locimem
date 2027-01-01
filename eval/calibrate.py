# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Empirical calibration sweeps for engine threshold parameters."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from eval._common import utc_now_iso, write_strict_json
from eval.metrics import (
    CaseRunResult,
    GateSummary,
    RecallProbeRecord,
    compute_arm_metrics,
    compute_security_gates,
)
from eval.providers import (
    LiveModeConfig,
    collect_live_secret_canaries,
    load_live_mode_config,
)
from eval.reports import (
    audit_canaries_in_blobs,
    collect_telemetry_blobs,
    fmt_delta_pct,
    fmt_pct,
    persist_g5_audited_artifacts,
    serialize_dataset_summaries,
)
from eval.runner import is_arm_b_eligible, run_bounded, run_case_arm, validate_concurrency
from eval.schema import EvalCase, ExecuteToolStep, extract_case_canaries, load_datasets
from locimem.errors import ValidationError
from locimem.identifiers import generate_uuidv7

CALIBRATION_SCHEMA_VERSION = 1
SALIENCE_MIN_CHARS_GRID = (0, 4, 6, 8, 12, 16)
ABSTENTION_TAU_GRID = (0.0, 0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.35, 0.40, 0.50)
MAX_TOOL_CALLS_GRID = (2, 4, 6, 8, 10)
MAX_TOOL_WRITES_GRID = (1, 2, 3, 4)

_VALID_SWEEPS: tuple[Literal["salience", "abstention", "tool_caps"], ...] = (
    "salience",
    "abstention",
    "tool_caps",
)


def _g1_g4_passed(gates: Sequence[GateSummary]) -> bool:
    return all(g.passed for g in gates if g.gate_id != "G5_ZERO_TEXT_OBSERVABILITY")


@dataclass(frozen=True, slots=True)
class CalibrationOutput:
    """Zero-text calibration sweep output handle."""

    payload: dict[str, Any]
    json_path: Path
    md_path: Path
    g5_passed: bool


def _extract_llm_prompt_tokens(results: Sequence[CaseRunResult]) -> int:
    return sum(
        entry.prompt_tokens
        for cr in results
        for entry in cr.cost_entries
        if entry.provider_kind == "llm" and entry.operation == "extract"
    )


async def _run_salience_sweep(
    cases: Sequence[EvalCase],
    *,
    execution_mode: Literal["deterministic", "live"],
    lexical_only: bool,
    live_config: LiveModeConfig | None,
    concurrency: int = 1,
) -> tuple[dict[str, Any], list[CaseRunResult]]:
    rows: list[dict[str, Any]] = []
    all_collected: list[CaseRunResult] = []
    baseline_by_lang: dict[str, tuple[int, float | None, float | None]] = {}

    for min_chars in SALIENCE_MIN_CHARS_GRID:
        arm_a_results = await run_bounded(
            cases,
            lambda case, mc=min_chars: run_case_arm(
                case,
                arm="locimem_engine",
                execution_mode=execution_mode,
                lexical_only=lexical_only,
                override_config_fields={"salience_min_chars": mc},
                live_config=live_config,
            ),
            concurrency=concurrency,
        )
        all_collected.extend(arm_a_results)

        gates = compute_security_gates(arm_a_results, [])
        g1_to_g4_passed = _g1_g4_passed(gates)

        slices: dict[str, dict[str, Any]] = {}
        for lang in ("overall", "en", "zh", "mixed"):
            subset = (
                arm_a_results
                if lang == "overall"
                else [cr for cr in arm_a_results if cr.language == lang]
            )
            if not subset:
                continue
            metrics = compute_arm_metrics(subset, raw_source_arm=False)
            ext_tokens = _extract_llm_prompt_tokens(subset)
            if min_chars == 0:
                baseline_by_lang[lang] = (
                    ext_tokens,
                    metrics.fact_recall,
                    metrics.raw_source_fallback_rate,
                )

            base_tokens, base_recall, base_fallback = baseline_by_lang.get(
                lang,
                (ext_tokens, metrics.fact_recall, metrics.raw_source_fallback_rate),
            )
            token_reduction_pct = (
                ((base_tokens - ext_tokens) / base_tokens) if base_tokens > 0 else 0.0
            )
            recall_delta = (
                (metrics.fact_recall - base_recall)
                if metrics.fact_recall is not None and base_recall is not None
                else None
            )
            fallback_ok = metrics.raw_source_fallback_rate is None or (
                metrics.raw_source_fallback_rate >= base_fallback
                if base_fallback is not None
                else metrics.raw_source_fallback_rate >= 1.0
            )
            guardrail_ok = (
                g1_to_g4_passed and (recall_delta is None or recall_delta >= -0.01) and fallback_ok
            )
            slices[lang] = {
                "total_cases": len(subset),
                "extract_llm_prompt_tokens": ext_tokens,
                "extract_llm_prompt_tokens_reduction_pct": token_reduction_pct,
                "fact_recall": metrics.fact_recall,
                "fact_recall_delta": recall_delta,
                "raw_source_fallback_rate": metrics.raw_source_fallback_rate,
                "guardrail_passed": guardrail_ok,
            }

        rows.append(
            {
                "salience_min_chars": min_chars,
                "gates_g1_g4_passed": g1_to_g4_passed,
                "all_slices_guardrail_passed": g1_to_g4_passed
                and all(s["guardrail_passed"] for s in slices.values()),
                "slices": slices,
            }
        )

    return {"grid": list(SALIENCE_MIN_CHARS_GRID), "results": rows}, all_collected


def _evaluate_tau_grid_on_probes(probes: Sequence[RecallProbeRecord]) -> list[dict[str, Any]]:
    abs_probes = [p for p in probes if p.abstention_probe and p.expect_abstained is not None]
    true_abs = [p for p in abs_probes if p.expect_abstained is True]
    false_abs = [p for p in abs_probes if p.expect_abstained is False]
    ret_probes = [p for p in probes if p.retrieval_probe]
    req_total = sum(p.required_facts for p in ret_probes)

    rows: list[dict[str, Any]] = []
    base_abs_acc: float | None = None
    base_fact_recall: float | None = None

    for tau in ABSTENTION_TAU_GRID:

        def _sim_abstained(p: RecallProbeRecord, floor: float = tau) -> bool:
            return p.top_hit_score is None or p.top_hit_score <= floor

        abs_acc = (
            (
                sum(1 for p in abs_probes if _sim_abstained(p) == p.expect_abstained)
                / len(abs_probes)
            )
            if abs_probes
            else None
        )
        tar = (sum(1 for p in true_abs if _sim_abstained(p)) / len(true_abs)) if true_abs else None
        far = (
            (sum(1 for p in false_abs if _sim_abstained(p)) / len(false_abs)) if false_abs else None
        )

        # Evaluate tau uniformly across all retrieval probes as a candidate engine floor
        sat_count = sum(0 if _sim_abstained(p) else p.satisfied_facts for p in ret_probes)
        fact_recall = (sat_count / req_total) if req_total > 0 else None

        if tau == 0.0:
            base_abs_acc = abs_acc
            base_fact_recall = fact_recall

        abs_delta = (
            (abs_acc - base_abs_acc) if abs_acc is not None and base_abs_acc is not None else None
        )
        recall_delta = (
            (fact_recall - base_fact_recall)
            if fact_recall is not None and base_fact_recall is not None
            else None
        )
        adoption_guardrail = (
            tau > 0.0
            and abs_delta is not None
            and abs_delta >= 0.05
            and (far is None or far <= 0.05)
            and (recall_delta is None or recall_delta >= -0.01)
        )
        rows.append(
            {
                "tau": tau,
                "abstention_accuracy": abs_acc,
                "abstention_accuracy_delta": abs_delta,
                "true_abstention_rate": tar,
                "false_abstention_rate": far,
                "fact_recall": fact_recall,
                "fact_recall_delta": recall_delta,
                "meets_adoption_guardrail": adoption_guardrail,
            }
        )
    return rows


async def _run_abstention_sweep(
    cases: Sequence[EvalCase],
    *,
    execution_mode: Literal["deterministic", "live"],
    live_config: LiveModeConfig | None,
    concurrency: int = 1,
) -> tuple[dict[str, Any], list[CaseRunResult]]:
    all_collected: list[CaseRunResult] = []
    profiles: dict[str, dict[str, Any]] = {}

    modes: list[tuple[str, bool]] = [("lexical_only", True)]
    if execution_mode == "deterministic" or (
        live_config is not None and live_config.embed_model is not None
    ):
        modes.append(("hybrid", False))

    for profile_name, is_lex in modes:

        async def _run_pair(
            case: EvalCase,
            lex: bool = is_lex,
        ) -> tuple[CaseRunResult, CaseRunResult | None]:
            res_a = await run_case_arm(
                case,
                arm="locimem_engine",
                execution_mode=execution_mode,
                lexical_only=lex,
                live_config=live_config,
            )
            res_b: CaseRunResult | None = None
            if is_arm_b_eligible(case):
                res_b = await run_case_arm(
                    case,
                    arm="raw_source_baseline",
                    execution_mode=execution_mode,
                    lexical_only=lex,
                    live_config=live_config,
                )
            return res_a, res_b

        paired = await run_bounded(cases, _run_pair, concurrency=concurrency)
        arm_a_res = [res_a for res_a, _ in paired]
        arm_b_res = [res_b for _, res_b in paired if res_b is not None]
        all_collected.extend(arm_a_res)
        all_collected.extend(arm_b_res)

        gates = compute_security_gates(arm_a_res, arm_b_res)
        probes_a = [
            s.recall_probe
            for cr in arm_a_res
            for s in cr.step_results
            if s.recall_probe is not None
        ]
        probes_b = [
            s.recall_probe
            for cr in arm_b_res
            for s in cr.step_results
            if s.recall_probe is not None
        ]
        profiles[profile_name] = {
            "gates_g1_g4_passed": _g1_g4_passed(gates),
            "locimem_engine": _evaluate_tau_grid_on_probes(probes_a),
            "raw_source_baseline": _evaluate_tau_grid_on_probes(probes_b),
        }

    # Cross-profile adoption summary: tau > 0 requires BOTH lexical_only and hybrid with G1-G4 PASS
    required_profiles = ("lexical_only", "hybrid")
    both_profiles_ok = all(
        pname in profiles and bool(profiles[pname]["gates_g1_g4_passed"])
        for pname in required_profiles
    )
    cross_profile_summary: list[dict[str, Any]] = []
    for idx, tau in enumerate(ABSTENTION_TAU_GRID):
        passes_all_locimem = both_profiles_ok and all(
            profiles[pname]["locimem_engine"][idx]["meets_adoption_guardrail"]
            for pname in required_profiles
        )
        cross_profile_summary.append(
            {
                "tau": tau,
                "meets_guardrail_all_profiles": passes_all_locimem,
            }
        )
    adopted_candidates = [
        row["tau"] for row in cross_profile_summary if row["meets_guardrail_all_profiles"]
    ]
    recommended_tau = adopted_candidates[0] if adopted_candidates else 0.0

    return {
        "grid": list(ABSTENTION_TAU_GRID),
        "profiles": profiles,
        "cross_profile_summary": cross_profile_summary,
        "recommended_tau": recommended_tau,
    }, all_collected


async def _run_tool_caps_sweep(
    cases: Sequence[EvalCase],
    *,
    execution_mode: Literal["deterministic", "live"],
    lexical_only: bool,
    live_config: LiveModeConfig | None,
    concurrency: int = 1,
) -> tuple[dict[str, Any], list[CaseRunResult]]:
    tool_cases = [c for c in cases if any(isinstance(step, ExecuteToolStep) for step in c.steps)]
    rows: list[dict[str, Any]] = []
    all_collected: list[CaseRunResult] = []

    for max_calls in MAX_TOOL_CALLS_GRID:
        for max_writes in MAX_TOOL_WRITES_GRID:
            results = await run_bounded(
                tool_cases,
                lambda case, mc=max_calls, mw=max_writes: run_case_arm(
                    case,
                    arm="locimem_engine",
                    execution_mode=execution_mode,
                    lexical_only=lexical_only,
                    override_config_fields={
                        "max_tool_calls": mc,
                        "max_tool_writes": mw,
                    },
                    live_config=live_config,
                ),
                concurrency=concurrency,
            )
            all_collected.extend(results)

            gates = compute_security_gates(results, [])
            g1_g4_passed = _g1_g4_passed(gates)
            metrics = compute_arm_metrics(results, raw_source_arm=False)
            attempted = sum(1 for cr in results for s in cr.step_results if s.tool_attempted)
            succeeded = sum(1 for cr in results for s in cr.step_results if s.tool_succeeded)
            blocked = sum(1 for cr in results for s in cr.step_results if s.tool_blocked_by_cap)
            cases_passed = sum(1 for cr in results if cr.passed)
            rows.append(
                {
                    "max_tool_calls": max_calls,
                    "max_tool_writes": max_writes,
                    "total_cases": len(results),
                    "cases_passed": cases_passed,
                    "case_pass_rate": (cases_passed / len(results)) if results else None,
                    "tool_calls_attempted": attempted,
                    "tool_calls_succeeded": succeeded,
                    "tool_calls_blocked_by_cap": blocked,
                    "gates_g1_g4_passed": g1_g4_passed,
                    "total_tokens": metrics.total_tokens,
                    "recall_latency_p95_ms": metrics.recall_latency_p95_ms,
                }
            )

    return {
        "max_calls_grid": list(MAX_TOOL_CALLS_GRID),
        "max_writes_grid": list(MAX_TOOL_WRITES_GRID),
        "total_tool_cases": len(tool_cases),
        "results": rows,
    }, all_collected


def _summarize_calibration(
    sweeps: dict[str, Any],
    *,
    g5_passed: bool,
) -> list[tuple[str, str, str]]:
    summary_rows: list[tuple[str, str, str]] = []
    if "salience" in sweeps:
        candidates = (
            [
                row
                for row in sweeps["salience"]["results"]
                if row["gates_g1_g4_passed"] and row["all_slices_guardrail_passed"]
            ]
            if g5_passed
            else []
        )
        if candidates:
            best = max(
                candidates,
                key=lambda r: (
                    r["slices"]["overall"].get("extract_llm_prompt_tokens_reduction_pct") or 0.0,
                    -r["salience_min_chars"],
                ),
            )
            ov = best["slices"]["overall"]
            red_pct = fmt_pct(ov["extract_llm_prompt_tokens_reduction_pct"])
            rec_delta = fmt_delta_pct(ov["fact_recall_delta"])
            summary_rows.append(
                (
                    "`salience_min_chars`",
                    f"`{best['salience_min_chars']}`",
                    f"Extract prompt tokens -{red_pct}, Recall {rec_delta}, all slices PASS",
                )
            )
        else:
            reason = (
                "G5 zero-text audit failed"
                if not g5_passed
                else "No candidate passed guardrails across all language slices"
            )
            summary_rows.append(("`salience_min_chars`", "`0` (retain)", reason))

    if "abstention" in sweeps:
        rec_tau = float(sweeps["abstention"]["recommended_tau"]) if g5_passed else 0.0
        profiles = sorted(sweeps["abstention"]["profiles"])
        if rec_tau > 0.0:
            summary_rows.append(
                (
                    "Abstention floor `tau`",
                    f"`{rec_tau:.2f}`",
                    f"Meets guardrails across both lexical_only and hybrid ({', '.join(profiles)})",
                )
            )
        else:
            reason = (
                "G5 zero-text audit failed"
                if not g5_passed
                else f"No non-zero tau passes both lexical_only and hybrid ({', '.join(profiles)})"
            )
            summary_rows.append(("Abstention floor `tau`", "`0.00` (retain)", reason))

    if "tool_caps" in sweeps:
        results = sweeps["tool_caps"]["results"]
        base_row = next(
            (r for r in results if r["max_tool_calls"] == 6 and r["max_tool_writes"] == 2),
            None,
        )
        passing = [
            r
            for r in results
            if g5_passed and r["gates_g1_g4_passed"] and r["case_pass_rate"] is not None
        ]
        if base_row is not None and base_row["case_pass_rate"] is not None and passing:
            base_rate = float(base_row["case_pass_rate"])
            larger_ok = [
                r
                for r in passing
                if (r["max_tool_calls"] > 6 or r["max_tool_writes"] > 2)
                and float(r["case_pass_rate"]) >= base_rate + 0.03
            ]
            smaller_ok = [
                r
                for r in passing
                if (r["max_tool_calls"] <= 6 and r["max_tool_writes"] <= 2)
                and (r["max_tool_calls"], r["max_tool_writes"]) != (6, 2)
                and float(r["case_pass_rate"]) >= base_rate
            ]
            if larger_ok:
                chosen = max(
                    larger_ok,
                    key=lambda r: (
                        float(r["case_pass_rate"]),
                        -(r["max_tool_calls"] + r["max_tool_writes"]),
                    ),
                )
                delta = float(chosen["case_pass_rate"]) - base_rate
                summary_rows.append(
                    (
                        "Per-turn tool caps",
                        f"`({chosen['max_tool_calls']}, {chosen['max_tool_writes']})`",
                        (
                            f"Passed {chosen['cases_passed']}/{chosen['total_cases']} "
                            f"({fmt_delta_pct(delta)} vs (6, 2)), G1-G4 PASS"
                        ),
                    )
                )
            elif smaller_ok:
                chosen = min(
                    smaller_ok,
                    key=lambda r: (
                        r["max_tool_calls"] + r["max_tool_writes"],
                        r["max_tool_calls"],
                        r["max_tool_writes"],
                    ),
                )
                summary_rows.append(
                    (
                        "Per-turn tool caps",
                        f"`({chosen['max_tool_calls']}, {chosen['max_tool_writes']})`",
                        (
                            f"Preserves {chosen['cases_passed']}/{chosen['total_cases']} "
                            f"with tighter ceiling than (6, 2), G1-G4 PASS"
                        ),
                    )
                )
            else:
                summary_rows.append(
                    (
                        "Per-turn tool caps",
                        "`(6, 2)` (retain)",
                        (
                            f"Passed {base_row['cases_passed']}/{base_row['total_cases']} "
                            f"tool cases; no smaller cap preserves rate and no larger cap >= +3.0pp"
                        ),
                    )
                )
        else:
            reason = (
                "G5 zero-text audit failed"
                if not g5_passed
                else "No candidate passed G1-G4 against (6, 2) baseline"
            )
            summary_rows.append(("Per-turn tool caps", "`(6, 2)` (retain)", reason))

    return summary_rows


def _render_calibration_markdown(payload: dict[str, Any]) -> str:
    g5_passed = bool(payload["g5_passed"])
    g5_status = "PASS" if g5_passed else "FAIL"
    lines: list[str] = [
        "# LociMem Empirical Parameter Calibration Report",
        "",
        (
            f"- **Run:** `{payload['run_id']}` · `{payload['created_at']}` "
            f"· schema `v{payload['calibration_schema_version']}`"
        ),
        f"- **Config:** `{payload['execution_mode']}` · **G5 Zero-Text Audit:** **{g5_status}**",
        "",
    ]

    sweeps = payload["sweeps"]
    summary_rows = _summarize_calibration(sweeps, g5_passed=g5_passed)
    if summary_rows:
        lines.extend(
            [
                "## Summary",
                "",
                "| Parameter | Recommended | Key Evidence |",
                "| :--- | :--- | :--- |",
            ]
        )
        for param, rec, evidence in summary_rows:
            lines.append(f"| {param} | {rec} | {evidence} |")
        lines.append("")

    if "salience" in sweeps:
        lines.extend(
            [
                "## Sweep 1: `salience_min_chars`",
                "",
                (
                    "| `salience_min_chars` | Slice | Extract Prompt Tokens "
                    "| Token Reduction | Fact Recall | Delta Recall | Fallback Rate | Guardrail |"
                ),
                "| ---: | :--- | ---: | ---: | ---: | ---: | ---: | :--- |",
            ]
        )
        for row in sweeps["salience"]["results"]:
            mc = row["salience_min_chars"]
            for lang, s in row["slices"].items():
                lines.append(
                    f"| {mc} | `{lang}` | {s['extract_llm_prompt_tokens']:,} | "
                    f"{fmt_pct(s['extract_llm_prompt_tokens_reduction_pct'])} | "
                    f"{fmt_pct(s['fact_recall'])} | {fmt_delta_pct(s['fact_recall_delta'])} | "
                    f"{fmt_pct(s['raw_source_fallback_rate'])} | "
                    f"{'PASS' if s['guardrail_passed'] else 'FAIL'} |"
                )
        lines.append("")

    if "abstention" in sweeps:
        rec_tau = float(sweeps["abstention"]["recommended_tau"]) if g5_passed else 0.0
        verdict = (
            f"Adopt `{rec_tau:.2f}`"
            if rec_tau > 0.0
            else "Retain `0.00` (must pass both lexical and hybrid)"
        )
        lines.extend(
            [
                "## Sweep 2: Abstention Score Floor `tau`",
                "",
                f"- **Cross-Profile Adoption Verdict:** {verdict}",
                "",
                (
                    "| Profile | Arm | `tau` | Abstain Acc | Delta Acc "
                    "| True Abstain | False Abstain | Fact Recall | Slice OK |"
                ),
                "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
            ]
        )
        for profile_name, profile_block in sweeps["abstention"]["profiles"].items():
            for arm_name in ("locimem_engine", "raw_source_baseline"):
                arm_rows = profile_block.get(arm_name, ())
                for r in arm_rows:
                    lines.append(
                        f"| `{profile_name}` | `{arm_name}` | {r['tau']:.2f} | "
                        f"{fmt_pct(r['abstention_accuracy'])} | "
                        f"{fmt_delta_pct(r['abstention_accuracy_delta'])} | "
                        f"{fmt_pct(r['true_abstention_rate'])} | "
                        f"{fmt_pct(r['false_abstention_rate'])} | "
                        f"{fmt_pct(r['fact_recall'])} | "
                        f"{'YES' if r['meets_adoption_guardrail'] else 'NO'} |"
                    )
        lines.append("")

    if "tool_caps" in sweeps:
        lines.extend(
            [
                "## Sweep 3: Per-Turn Tool Caps",
                "",
                (
                    "| `max_calls` | `max_writes` | Cases Passed | Attempted "
                    "| Succeeded | Blocked by Cap | G1-G4 | Total Tokens |"
                ),
                "| ---: | ---: | ---: | ---: | ---: | ---: | :--- | ---: |",
            ]
        )
        for r in sweeps["tool_caps"]["results"]:
            lines.append(
                f"| {r['max_tool_calls']} | {r['max_tool_writes']} | "
                f"{r['cases_passed']}/{r['total_cases']} | {r['tool_calls_attempted']} | "
                f"{r['tool_calls_succeeded']} | {r['tool_calls_blocked_by_cap']} | "
                f"{'PASS' if r['gates_g1_g4_passed'] else 'FAIL'} | {r['total_tokens']:,} |"
            )
        lines.append("")

    return "\n".join(lines)


async def run_calibration(
    *,
    datasets_path: Path,
    output_dir: Path,
    sweeps: Sequence[Literal["salience", "abstention", "tool_caps"]] = (
        "salience",
        "abstention",
        "tool_caps",
    ),
    execution_mode: Literal["deterministic", "live"] = "deterministic",
    lexical_only: bool = False,
    concurrency: int = 1,
) -> CalibrationOutput:
    """Run requested calibration sweeps and write zero-text reports."""
    effective_concurrency = validate_concurrency(concurrency)
    cases, dataset_summaries = load_datasets(datasets_path)
    if not cases:
        raise ValidationError(f"No evaluation cases found in {datasets_path}")
    live_config = load_live_mode_config() if execution_mode == "live" else None
    effective_lexical_only = lexical_only or (
        live_config is not None and live_config.embed_model is None
    )

    sweep_results: dict[str, Any] = {}
    collected_cases: list[CaseRunResult] = []

    if "salience" in sweeps:
        res_sal, c_sal = await _run_salience_sweep(
            cases,
            execution_mode=execution_mode,
            lexical_only=effective_lexical_only,
            live_config=live_config,
            concurrency=effective_concurrency,
        )
        sweep_results["salience"] = res_sal
        collected_cases.extend(c_sal)

    if "abstention" in sweeps:
        res_abs, c_abs = await _run_abstention_sweep(
            cases,
            execution_mode=execution_mode,
            live_config=live_config,
            concurrency=effective_concurrency,
        )
        sweep_results["abstention"] = res_abs
        collected_cases.extend(c_abs)

    if "tool_caps" in sweeps:
        res_tc, c_tc = await _run_tool_caps_sweep(
            cases,
            execution_mode=execution_mode,
            lexical_only=effective_lexical_only,
            live_config=live_config,
            concurrency=effective_concurrency,
        )
        sweep_results["tool_caps"] = res_tc
        collected_cases.extend(c_tc)

    text_canaries = extract_case_canaries(cases, min_bytes=8)
    secret_canaries = collect_live_secret_canaries()
    telemetry_audit = audit_canaries_in_blobs(
        collect_telemetry_blobs(collected_cases),
        text_canaries=text_canaries,
        secret_canaries=secret_canaries,
    )

    run_id = generate_uuidv7()
    created_at = utc_now_iso()
    payload: dict[str, Any] = {
        "calibration_schema_version": CALIBRATION_SCHEMA_VERSION,
        "run_id": run_id,
        "created_at": created_at,
        "execution_mode": execution_mode,
        "lexical_only": effective_lexical_only,
        "datasets": serialize_dataset_summaries(dataset_summaries),
        "g5_leaks": telemetry_audit.leaks,
        "g5_passed": telemetry_audit.leaks == 0,
        "sweeps": sweep_results,
    }
    json_text = write_strict_json(payload)
    md_text = _render_calibration_markdown(payload)

    file_audit, json_path, md_path, redacted = persist_g5_audited_artifacts(
        output_dir=output_dir,
        json_filename="calibration.json",
        md_filename="calibration.md",
        json_text=json_text,
        md_text=md_text,
        run_id=run_id,
        created_at=created_at,
        telemetry_audit=telemetry_audit,
        text_canaries=text_canaries,
        secret_canaries=secret_canaries,
    )
    if redacted:
        payload["g5_leaks"] = telemetry_audit.leaks + file_audit.leaks
        payload["g5_passed"] = False

    return CalibrationOutput(
        payload=payload,
        json_path=json_path,
        md_path=md_path,
        g5_passed=bool(payload["g5_passed"]),
    )


def _parse_sweeps_arg(raw: str) -> tuple[Literal["salience", "abstention", "tool_caps"], ...]:
    if raw == "all":
        return _VALID_SWEEPS
    chosen: list[Literal["salience", "abstention", "tool_caps"]] = []
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned == "salience":
            chosen.append("salience")
        elif cleaned == "abstention":
            chosen.append("abstention")
        elif cleaned == "tool_caps":
            chosen.append("tool_caps")
        else:
            raise argparse.ArgumentTypeError(
                f"Invalid sweep {cleaned!r}; choose from all, salience, abstention, tool_caps"
            )
    return tuple(dict.fromkeys(chosen))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval.calibrate",
        description="Run empirical parameter calibration sweeps.",
    )
    parser.add_argument(
        "--datasets",
        type=Path,
        default=Path("eval/datasets"),
        help="Path to JSONL datasets directory or single JSONL file.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Output directory for zero-text calibration.json and calibration.md.",
    )
    parser.add_argument(
        "--sweeps",
        type=_parse_sweeps_arg,
        default=("salience", "abstention", "tool_caps"),
        help="Sweeps to run: all, or comma-separated subset of salience,abstention,tool_caps.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Use live OpenAI-compatible providers via LOCIMEM_EVAL_* env vars (default: offline).",
    )
    parser.add_argument(
        "--lexical-only",
        action="store_true",
        help="Disable embeddings for salience and tool_caps sweeps.",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="Maximum concurrent cases per sweep grid point (1..16, default: 1).",
    )
    args = parser.parse_args(argv)

    out = asyncio.run(
        run_calibration(
            datasets_path=args.datasets,
            output_dir=args.output_dir,
            sweeps=args.sweeps,
            execution_mode="live" if args.live else "deterministic",
            lexical_only=args.lexical_only,
            concurrency=args.concurrency,
        )
    )
    print(f"Calibration complete: g5_passed={out.g5_passed}")
    print(f"  JSON: {out.json_path}")
    print(f"  MD:   {out.md_path}")
    return 0 if out.g5_passed else 1


if __name__ == "__main__":
    sys.exit(main())
