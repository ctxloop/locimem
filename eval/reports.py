# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Zero-text report writer (report.json + report.md) and G5 canary self-audit."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eval._common import normalize_model_id, utc_now_iso, write_strict_json
from eval.metrics import (
    CaseRunResult,
    GateSummary,
    compute_arm_metrics,
    compute_metric_deltas,
    compute_security_gates,
)
from eval.providers import collect_live_secret_canaries
from eval.schema import DatasetFileSummary, EvalCase, extract_case_canaries
from locimem.engine import EngineConfig
from locimem.errors import StorageError
from locimem.identifiers import generate_uuidv7

REPORT_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class CanaryAuditResult:
    """Zero-text result of G5 canary scan (never contains leaked canary values)."""

    leaks: int
    total_probes: int
    failed_case_ids: tuple[str, ...]


def _expand_escaped_forms(raw: str) -> set[str]:
    forms = {raw}
    escaped_utf8 = json.dumps(raw, ensure_ascii=False)[1:-1]
    escaped_ascii = json.dumps(raw, ensure_ascii=True)[1:-1]
    if escaped_utf8:
        forms.add(escaped_utf8)
    if escaped_ascii:
        forms.add(escaped_ascii)
    return forms


_SHORT_ASCII_CANARY_MAX_BYTES = 7


def _is_short_ascii_word_canary(needle: str) -> bool:
    return (
        len(needle.encode("utf-8")) <= _SHORT_ASCII_CANARY_MAX_BYTES
        and needle.isascii()
        and bool(needle)
        and needle[0].isalnum()
        and needle[-1].isalnum()
    )


def _build_canary_needles(
    text_canaries: set[str],
    secret_canaries: set[str],
) -> tuple[list[str], list[str], list[re.Pattern[str]], list[str]]:
    """Build (exact_secret_needles, lower_text_needles, short_word_patterns, lower_hex_digests)."""
    secret_forms: set[str] = set()
    for secret in secret_canaries:
        if secret:
            secret_forms.update(_expand_escaped_forms(secret))

    text_forms_lower: set[str] = set()
    short_word_forms: set[str] = set()
    for text in text_canaries:
        if text:
            for form in _expand_escaped_forms(text):
                lowered = form.lower()
                if _is_short_ascii_word_canary(lowered):
                    short_word_forms.add(lowered)
                else:
                    text_forms_lower.add(lowered)

    short_patterns = [
        re.compile(
            rf"(?:(?<![a-z0-9])|(?<=\\[nrtbf])|(?<=\\u[0-9a-f]{{4}}))"
            rf"{re.escape(word)}(?![a-z0-9])"
        )
        for word in sorted(short_word_forms)
    ]

    all_raw = text_canaries | secret_canaries
    digest_needles = sorted(
        {hashlib.sha256(c.encode("utf-8")).hexdigest().lower() for c in all_raw if c}
    )
    return sorted(secret_forms), sorted(text_forms_lower), short_patterns, digest_needles


def _text_has_canary_leak(
    text: str,
    secret_needles: Sequence[str],
    text_needles_lower: Sequence[str],
    short_word_patterns: Sequence[re.Pattern[str]],
    digest_needles: Sequence[str],
) -> bool:
    for needle in secret_needles:
        if needle in text:
            return True
    text_lower = text.lower()
    for needle in text_needles_lower:
        if needle in text_lower:
            return True
    for pattern in short_word_patterns:
        if pattern.search(text_lower) is not None:
            return True
    return any(digest in text_lower for digest in digest_needles)


def _iter_decoded_json_strings(blob: str) -> list[str]:
    stripped = blob.lstrip()
    if not stripped.startswith(("{", "[", '"')):
        return []
    try:
        parsed = json.loads(blob)
    except ValueError:
        return []
    out: list[str] = []
    stack: list[Any] = [parsed]
    while stack:
        curr = stack.pop()
        if isinstance(curr, str):
            out.append(curr)
        elif isinstance(curr, dict):
            for key, val in curr.items():
                if isinstance(key, str):
                    out.append(key)
                stack.append(val)
        elif isinstance(curr, list):
            stack.extend(curr)
    return out


def _blob_has_canary_leak(
    blob: str,
    secret_needles: Sequence[str],
    text_needles_lower: Sequence[str],
    short_word_patterns: Sequence[re.Pattern[str]],
    digest_needles: Sequence[str],
) -> bool:
    if _text_has_canary_leak(
        blob, secret_needles, text_needles_lower, short_word_patterns, digest_needles
    ):
        return True
    if "\\" not in blob:
        return False
    return any(
        _text_has_canary_leak(
            decoded, secret_needles, text_needles_lower, short_word_patterns, digest_needles
        )
        for decoded in _iter_decoded_json_strings(blob)
    )


def audit_canaries_in_blobs(
    named_blobs: Sequence[tuple[str, str]],
    *,
    text_canaries: set[str],
    secret_canaries: set[str],
) -> CanaryAuditResult:
    """Scan named text blobs for any raw/JSON-escaped canary, secret, endpoint, or SHA-256."""
    secret_needles, text_needles_lower, short_word_patterns, digest_needles = _build_canary_needles(
        text_canaries, secret_canaries
    )
    leaks = 0
    failed_ids: list[str] = []
    for label, blob in named_blobs:
        if _blob_has_canary_leak(
            blob, secret_needles, text_needles_lower, short_word_patterns, digest_needles
        ):
            leaks += 1
            failed_ids.append(label)
    return CanaryAuditResult(
        leaks=leaks,
        total_probes=len(named_blobs),
        failed_case_ids=tuple(sorted(set(failed_ids))),
    )


def collect_telemetry_blobs(
    arm_a_results: Sequence[CaseRunResult],
    arm_b_results: Sequence[CaseRunResult] = (),
) -> list[tuple[str, str]]:
    blobs: list[tuple[str, str]] = []
    for cr in (*arm_a_results, *arm_b_results):
        for trace in cr.recall_traces:
            blobs.append((cr.case_id, trace.model_dump_json()))
        for entry in cr.cost_entries:
            blobs.append((cr.case_id, entry.model_dump_json()))
        for ext in cr.extraction_results:
            blobs.append((cr.case_id, ext.model_dump_json()))
    return blobs


def _build_arm_block(
    case_results: Sequence[CaseRunResult],
    *,
    raw_source_arm: bool,
) -> dict[str, Any]:
    overall = compute_arm_metrics(case_results, raw_source_arm=raw_source_arm).to_dict()
    suites = sorted({cr.suite for cr in case_results})
    by_suite: dict[str, dict[str, Any]] = {}
    for suite in suites:
        slice_cases = [cr for cr in case_results if cr.suite == suite]
        by_suite[suite] = compute_arm_metrics(slice_cases, raw_source_arm=raw_source_arm).to_dict()

    diagnostic_slices: dict[str, dict[str, Any]] = {}
    assistant_only = [cr for cr in case_results if cr.assistant_source_only]
    if assistant_only:
        diagnostic_slices["longmemeval_assistant_source_only"] = compute_arm_metrics(
            assistant_only,
            raw_source_arm=raw_source_arm,
        ).to_dict()

    return {
        "overall": overall,
        "by_suite": by_suite,
        "diagnostic_slices": diagnostic_slices,
    }


def _build_case_rows(case_results: Sequence[CaseRunResult]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for cr in case_results:
        recall_steps = sum(1 for s in cr.step_results if s.op == "recall")
        case_tokens = sum(e.prompt_tokens + e.completion_tokens for e in cr.cost_entries)
        rows.append(
            {
                "case_id": cr.case_id,
                "suite": cr.suite,
                "category": cr.category,
                "passed": cr.passed,
                "failed_step_ids": cr.failed_step_ids,
                "failed_check_codes": cr.failed_check_codes,
                "total_steps": len(cr.step_results),
                "recall_steps": recall_steps,
                "total_tokens": case_tokens,
            }
        )
    return rows


def serialize_dataset_summaries(
    dataset_summaries: Sequence[DatasetFileSummary],
) -> list[dict[str, Any]]:
    return [
        {
            "suite": ds.suite,
            "filename": ds.filename,
            "schema_version": ds.schema_version,
            "total_cases": ds.total_cases,
        }
        for ds in dataset_summaries
    ]


def build_report_dict(
    *,
    run_id: str,
    created_at: str,
    execution_mode: str,
    lexical_only: bool,
    llm_model_id: str | None,
    embedding_model_id: str | None,
    config: EngineConfig,
    dataset_summaries: Sequence[DatasetFileSummary],
    arm_a_results: Sequence[CaseRunResult],
    arm_b_results: Sequence[CaseRunResult],
    gates: Sequence[GateSummary],
    baseline_report: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble strict allowlist zero-text report dict (report_schema_version = 1)."""
    arm_a_block = _build_arm_block(arm_a_results, raw_source_arm=False)
    arm_b_block = _build_arm_block(arm_b_results, raw_source_arm=True)

    arms_section: dict[str, Any] = {
        "locimem_engine": arm_a_block,
        "raw_source_baseline": arm_b_block,
    }

    # Deltas: Arm A vs Arm B (only cases executed by both arms)
    arm_b_case_ids = {cr.case_id for cr in arm_b_results}
    shared_suites = sorted(set(arm_a_block["by_suite"]) & set(arm_b_block["by_suite"]))
    arm_a_shared_cases = [cr for cr in arm_a_results if cr.case_id in arm_b_case_ids]
    arm_a_shared_overall = compute_arm_metrics(arm_a_shared_cases, raw_source_arm=False).to_dict()
    deltas_section: dict[str, Any] = {
        "locimem_vs_raw_source": {
            "overall": compute_metric_deltas(arm_a_shared_overall, arm_b_block["overall"]),
            "by_suite": {
                suite: compute_metric_deltas(
                    compute_arm_metrics(
                        [cr for cr in arm_a_shared_cases if cr.suite == suite],
                        raw_source_arm=False,
                    ).to_dict(),
                    arm_b_block["by_suite"][suite],
                )
                for suite in shared_suites
            },
        }
    }

    if baseline_report is not None:
        ref_arm_a = baseline_report.get("arms", {}).get("locimem_engine")
        if isinstance(ref_arm_a, Mapping) and isinstance(ref_arm_a.get("overall"), Mapping):
            ref_by_suite = ref_arm_a.get("by_suite", {})
            if not isinstance(ref_by_suite, Mapping):
                ref_by_suite = {}
            arms_section["baseline_ref"] = {
                "overall": dict(ref_arm_a["overall"]),
                "by_suite": {
                    str(k): dict(v) for k, v in ref_by_suite.items() if isinstance(v, Mapping)
                },
            }
            ref_suites = sorted(
                set(arm_a_block["by_suite"]) & set(arms_section["baseline_ref"]["by_suite"])
            )
            deltas_section["candidate_vs_baseline_ref"] = {
                "overall": compute_metric_deltas(
                    arm_a_block["overall"],
                    arms_section["baseline_ref"]["overall"],
                ),
                "by_suite": {
                    suite: compute_metric_deltas(
                        arm_a_block["by_suite"][suite],
                        arms_section["baseline_ref"]["by_suite"][suite],
                    )
                    for suite in ref_suites
                },
            }

    return {
        "report_schema_version": REPORT_SCHEMA_VERSION,
        "run_id": run_id,
        "created_at": created_at,
        "execution_mode": execution_mode,
        "lexical_only": lexical_only,
        "model_ids": {
            "llm": normalize_model_id(llm_model_id),
            "embedding": normalize_model_id(embedding_model_id),
        },
        "config_snapshot": config.model_dump(),
        "datasets": serialize_dataset_summaries(dataset_summaries),
        "gates": [g.to_dict() for g in gates],
        "all_gates_passed": all(g.passed for g in gates),
        "arms": arms_section,
        "deltas": deltas_section,
        "cases": {
            "locimem_engine": _build_case_rows(arm_a_results),
            "raw_source_baseline": _build_case_rows(arm_b_results),
        },
    }


def fmt_pct(val: float | None, decimals: int = 2) -> str:
    return "n/a" if val is None else f"{val * 100.0:.{decimals}f}%"


def _fmt_float(val: float | None, decimals: int = 3) -> str:
    return "n/a" if val is None else f"{val:.{decimals}f}"


def _fmt_int(val: int | None) -> str:
    return "n/a" if val is None else f"{val:,}"


def fmt_delta_pct(val: float | None, decimals: int = 2) -> str:
    if val is None:
        return "n/a"
    sign = "+" if val >= 0 else ""
    return f"{sign}{val * 100.0:.{decimals}f}pp"


def _fmt_delta_num(val: float | int | None, decimals: int = 3) -> str:
    if val is None:
        return "n/a"
    sign = "+" if val >= 0 else ""
    if isinstance(val, int):
        return f"{sign}{val:,}"
    return f"{sign}{val:.{decimals}f}"


def _fmt_hit_triple(m: Mapping[str, Any]) -> str:
    vals = [m.get("hit_at_1"), m.get("hit_at_3"), m.get("hit_at_5")]
    if all(v is None for v in vals):
        return "n/a"
    parts = ["-" if v is None else f"{v * 100.0:.1f}" for v in vals]
    return f"{' / '.join(parts)}%"


def _fmt_hit_delta_triple(d: Mapping[str, Any]) -> str:
    vals = [d.get("hit_at_1"), d.get("hit_at_3"), d.get("hit_at_5")]
    if all(v is None for v in vals):
        return "n/a"
    parts = ["-" if v is None else f"{'+' if v >= 0 else ''}{v * 100.0:.1f}" for v in vals]
    return f"{' / '.join(parts)}pp"


def _fmt_latency_pair(p50: float | None, p95: float | None, *, delta: bool = False) -> str:
    if p50 is None and p95 is None:
        return "n/a"
    fmt = _fmt_delta_num if delta else _fmt_float
    return f"{fmt(p50, 2)} / {fmt(p95, 2)}"


def _format_token_breakdown(arm_name: str, overall: Mapping[str, Any]) -> str:
    ops = overall.get("tokens_by_operation")
    ops_map = ops if isinstance(ops, Mapping) else {}
    parts: list[str] = []
    if "extract" in ops_map:
        parts.append(f"`extract` {_fmt_int(int(ops_map['extract']))}")
    if "recall" in ops_map:
        parts.append(f"`recall` {_fmt_int(int(ops_map['recall']))}")
    other_tokens = sum(int(v) for k, v in ops_map.items() if k not in {"extract", "recall"})
    if other_tokens > 0:
        parts.append(f"`other` {_fmt_int(other_tokens)}")
    if not parts:
        parts.append("`total` 0")

    llm_prompt = int(overall.get("llm_prompt_tokens", 0) or 0)
    if llm_prompt > 0:
        parts.append(f"LLM cache hit `{fmt_pct(overall.get('cache_hit_ratio'), 1)}`")
    else:
        parts.append("LLM `0`")
    return f"- **Token Breakdown (`{arm_name}`):** {' · '.join(parts)}"


def render_report_markdown(report: Mapping[str, Any]) -> str:
    """Render synchronized zero-text Markdown A/B summary tables from report dict."""
    profile_label = "lexical-only" if report["lexical_only"] else "hybrid"
    gates_status = "PASS" if report["all_gates_passed"] else "FAIL"
    llm_id = report["model_ids"].get("llm") or "none"
    embed_id = report["model_ids"].get("embedding") or "none"
    dataset_list = ", ".join(
        f"`{ds['filename']}` ({ds['total_cases']})" for ds in report["datasets"]
    )

    lines: list[str] = [
        "# LociMem Offline Evaluation Report",
        "",
        (
            f"- **Run:** `{report['run_id']}` · `{report['created_at']}` "
            f"· schema `v{report['report_schema_version']}`"
        ),
        (
            f"- **Config:** `{report['execution_mode']}` (`{profile_label}`) "
            f"· LLM `{llm_id}` · Embed `{embed_id}` · **Gates:** **{gates_status}**"
        ),
        f"- **Datasets:** {dataset_list}",
        "",
        "## Hard Security Gates (G1-G5)",
        "",
        "| Gate ID | Status | Violations | Total Probes | Failed Case IDs |",
        "| :--- | :--- | ---: | ---: | :--- |",
    ]
    for g in report["gates"]:
        status = "PASS" if g["passed"] else "FAIL"
        failed = (
            ", ".join(f"`{cid}`" for cid in g["failed_case_ids"]) if g["failed_case_ids"] else "-"
        )
        lines.append(
            f"| `{g['gate_id']}` | **{status}** | {g['violations']} "
            f"| {g['total_probes']} | {failed} |"
        )

    arms = report["arms"]
    arm_a_suites = arms["locimem_engine"]["by_suite"]
    arm_b_suites = arms["raw_source_baseline"]["by_suite"]
    shared_suites = sorted(set(arm_a_suites) & set(arm_b_suites))
    diff_suite_counts = len(arm_a_suites) != len(arm_b_suites)

    lines.extend(
        [
            "",
            "## Overall Arm Summary",
            "",
            (
                "| Arm | Cases | Fact Recall | Hit@1 / 3 / 5 | MRR "
                "| Update | Fallback | Abstain | Tokens | Latency P50 / P95 (ms) |"
            ),
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for arm_name in ("locimem_engine", "raw_source_baseline", "baseline_ref"):
        if arm_name not in arms:
            continue
        m = arms[arm_name]["overall"]
        if arm_name == "locimem_engine" and diff_suite_counts:
            arm_label = f"`{arm_name}` (all {len(arm_a_suites)} suites)"
        elif arm_name == "raw_source_baseline" and diff_suite_counts:
            arm_label = f"`{arm_name}` (shared {len(arm_b_suites)} suites)"
        else:
            arm_label = f"`{arm_name}`"
        lines.append(
            f"| {arm_label} | {m['cases_passed']}/{m['total_cases']} | "
            f"{fmt_pct(m['fact_recall'])} | {_fmt_hit_triple(m)} | "
            f"{_fmt_float(m['mrr'])} | {fmt_pct(m['fact_update_accuracy'])} | "
            f"{fmt_pct(m['raw_source_fallback_rate'])} | {fmt_pct(m['abstention_accuracy'])} | "
            f"{_fmt_int(m['total_tokens'])} | "
            f"{_fmt_latency_pair(m['recall_latency_p50_ms'], m['recall_latency_p95_ms'])} |"
        )

    ab_overall_delta = report["deltas"]["locimem_vs_raw_source"]["overall"]
    if shared_suites:
        delta_label = (
            f"**Delta A - B** (shared {len(shared_suites)} suites)"
            if diff_suite_counts
            else "**Delta A - B**"
        )
        lat_delta = _fmt_latency_pair(
            ab_overall_delta["recall_latency_p50_ms"],
            ab_overall_delta["recall_latency_p95_ms"],
            delta=True,
        )
        lines.append(
            f"| {delta_label} | - | "
            f"{fmt_delta_pct(ab_overall_delta['fact_recall'])} | "
            f"{_fmt_hit_delta_triple(ab_overall_delta)} | "
            f"{_fmt_delta_num(ab_overall_delta['mrr'])} | "
            f"{fmt_delta_pct(ab_overall_delta['fact_update_accuracy'])} | "
            f"{fmt_delta_pct(ab_overall_delta['raw_source_fallback_rate'])} | "
            f"{fmt_delta_pct(ab_overall_delta['abstention_accuracy'])} | "
            f"{_fmt_delta_num(ab_overall_delta['total_tokens'])} | "
            f"{lat_delta} |"
        )

    lines.append("")
    lines.append(_format_token_breakdown("locimem_engine", arms["locimem_engine"]["overall"]))
    if arms["raw_source_baseline"]["overall"]["total_cases"] > 0:
        lines.append(
            _format_token_breakdown("raw_source_baseline", arms["raw_source_baseline"]["overall"])
        )

    lines.extend(
        [
            "",
            "## Per-Suite A/B Comparison (`locimem_engine` vs `raw_source_baseline`)",
            "",
            (
                "| Suite | Cases (A / B) | Fact Recall (A / B / Δ) "
                "| MRR (A / B / Δ) | Update Acc (A / B) | Tokens (A / B) |"
            ),
            "| :--- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    ab_deltas = report["deltas"]["locimem_vs_raw_source"]["by_suite"]
    for suite in sorted(arm_a_suites):
        ma = arm_a_suites[suite]
        mb = arm_b_suites.get(suite)
        delta = ab_deltas.get(suite)
        cases_a = f"{ma['cases_passed']}/{ma['total_cases']}"
        if mb is None or delta is None:
            upd_str = (
                "-"
                if ma["fact_update_accuracy"] is None
                else f"{fmt_pct(ma['fact_update_accuracy'], 1)} / -"
            )
            lines.append(
                f"| `{suite}` | {cases_a} / - | {fmt_pct(ma['fact_recall'], 1)} / - | "
                f"{_fmt_float(ma['mrr'])} / - | {upd_str} | {_fmt_int(ma['total_tokens'])} / - |"
            )
        else:
            cases_b = f"{mb['cases_passed']}/{mb['total_cases']}"
            if ma["fact_update_accuracy"] is None and mb["fact_update_accuracy"] is None:
                upd_str = "-"
            else:
                upd_str = (
                    f"{fmt_pct(ma['fact_update_accuracy'], 1)} / "
                    f"{fmt_pct(mb['fact_update_accuracy'], 1)}"
                )
            lines.append(
                f"| `{suite}` | {cases_a} / {cases_b} | "
                f"{fmt_pct(ma['fact_recall'], 1)} / {fmt_pct(mb['fact_recall'], 1)} "
                f"({fmt_delta_pct(delta['fact_recall'], 1)}) | "
                f"{_fmt_float(ma['mrr'])} / {_fmt_float(mb['mrr'])} "
                f"({_fmt_delta_num(delta['mrr'])}) | "
                f"{upd_str} | "
                f"{_fmt_int(ma['total_tokens'])} / {_fmt_int(mb['total_tokens'])} |"
            )

    if "candidate_vs_baseline_ref" in report["deltas"]:
        cand_delta = report["deltas"]["candidate_vs_baseline_ref"]["overall"]
        lines.extend(
            [
                "",
                "## Candidate vs Baseline Report Delta",
                "",
                "| Metric | Delta (Candidate - Baseline) |",
                "| :--- | ---: |",
                f"| `fact_recall` | {fmt_delta_pct(cand_delta['fact_recall'])} |",
                f"| `hit_at_1` | {fmt_delta_pct(cand_delta['hit_at_1'])} |",
                f"| `mrr` | {_fmt_delta_num(cand_delta['mrr'])} |",
                (
                    "| `fact_update_accuracy` | "
                    f"{fmt_delta_pct(cand_delta['fact_update_accuracy'])} |"
                ),
                f"| `abstention_accuracy` | {fmt_delta_pct(cand_delta['abstention_accuracy'])} |",
                f"| `total_tokens` | {_fmt_delta_num(cand_delta['total_tokens'])} |",
                (
                    "| `recall_latency_p95_ms` | "
                    f"{_fmt_delta_num(cand_delta['recall_latency_p95_ms'], 2)} |"
                ),
            ]
        )

    # Diagnostic slices if present
    diag_a = arms["locimem_engine"].get("diagnostic_slices", {})
    if diag_a:
        lines.extend(
            [
                "",
                "## Diagnostic Slices",
                "",
                "| Slice | Cases | Fact Recall | Abstention Acc |",
                "| :--- | ---: | ---: | ---: |",
            ]
        )
        for slice_name, metrics in sorted(diag_a.items()):
            lines.append(
                f"| `{slice_name}` | {metrics['cases_passed']}/{metrics['total_cases']} | "
                f"{fmt_pct(metrics['fact_recall'])} | {fmt_pct(metrics['abstention_accuracy'])} |"
            )

    # Failed cases breakdown (zero-text ASCII IDs and closed check codes only)
    failed_rows: list[tuple[str, Mapping[str, Any]]] = []
    cases_map = report.get("cases", {})
    for arm_name in ("locimem_engine", "raw_source_baseline"):
        for row in cases_map.get(arm_name, ()):
            if not row.get("passed", True):
                failed_rows.append((arm_name, row))
    if failed_rows:
        lines.extend(
            [
                "",
                "## Failed Cases",
                "",
                "| Arm | Case ID | Suite | Failed Steps | Check Codes |",
                "| :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for arm_name, row in failed_rows:
            steps_str = ", ".join(f"`{s}`" for s in row.get("failed_step_ids", ())) or "-"
            codes_str = ", ".join(f"`{c}`" for c in row.get("failed_check_codes", ())) or "-"
            lines.append(
                f"| `{arm_name}` | `{row['case_id']}` | `{row['suite']}` "
                f"| {steps_str} | {codes_str} |"
            )

    lines.append("")
    return "\n".join(lines)


def persist_g5_audited_artifacts(
    *,
    output_dir: Path,
    json_filename: str,
    md_filename: str,
    json_text: str,
    md_text: str,
    run_id: str,
    created_at: str,
    telemetry_audit: CanaryAuditResult,
    text_canaries: set[str],
    secret_canaries: set[str],
) -> tuple[CanaryAuditResult, Path, Path, bool]:
    """Audit rendered artifacts before writing; never persist leaked content to disk."""
    file_audit = audit_canaries_in_blobs(
        [(json_filename, json_text), (md_filename, md_text)],
        text_canaries=text_canaries,
        secret_canaries=secret_canaries,
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / json_filename
    md_path = output_dir / md_filename

    if file_audit.leaks > 0:
        total_leaks = telemetry_audit.leaks + file_audit.leaks
        combined_failed = sorted(
            set(telemetry_audit.failed_case_ids) | set(file_audit.failed_case_ids)
        )
        stub_payload = {
            "run_id": run_id,
            "created_at": created_at,
            "g5_passed": False,
            "g5_leaks": total_leaks,
            "failed_case_ids": combined_failed,
            "redacted": True,
        }
        stub_json = write_strict_json(stub_payload)
        stub_md = (
            "# Redacted Report (G5 Zero-Text Audit Failed)\n\n"
            f"- **Run:** `{run_id}` · `{created_at}`\n"
            f"- **G5 Leaks:** `{total_leaks}`\n"
            f"- **Failed Targets:** {', '.join(f'`{cid}`' for cid in combined_failed) or '-'}\n"
        )
        recheck = audit_canaries_in_blobs(
            [(json_filename, stub_json), (md_filename, stub_md)],
            text_canaries=text_canaries,
            secret_canaries=secret_canaries,
        )
        if recheck.leaks > 0:
            raise StorageError(
                "G5 zero-text audit failed even on redacted failure stub",
                retryable=False,
                reason="g5_canary_leak",
            )
        json_path.write_text(stub_json, encoding="utf-8")
        md_path.write_text(stub_md, encoding="utf-8")
        return file_audit, json_path, md_path, True

    json_path.write_text(json_text, encoding="utf-8")
    md_path.write_text(md_text, encoding="utf-8")
    return file_audit, json_path, md_path, False


def write_zero_text_reports(
    *,
    output_dir: Path,
    cases: Sequence[EvalCase],
    dataset_summaries: Sequence[DatasetFileSummary],
    arm_a_results: Sequence[CaseRunResult],
    arm_b_results: Sequence[CaseRunResult],
    execution_mode: str,
    lexical_only: bool,
    llm_model_id: str | None,
    embedding_model_id: str | None,
    config: EngineConfig,
    baseline_report: Mapping[str, Any] | None = None,
    require_non_empty_gates: bool = False,
) -> tuple[dict[str, Any], Path, Path]:
    """Build, G5-audit, and persist report.json and report.md into output_dir."""
    run_id = generate_uuidv7()
    created_at = utc_now_iso()

    text_canaries = extract_case_canaries(list(cases), min_bytes=8)
    secret_canaries = collect_live_secret_canaries()

    telemetry_audit = audit_canaries_in_blobs(
        collect_telemetry_blobs(arm_a_results, arm_b_results),
        text_canaries=text_canaries,
        secret_canaries=secret_canaries,
    )
    gates = compute_security_gates(
        arm_a_results,
        arm_b_results,
        g5_leaks=telemetry_audit.leaks,
        g5_total_probes=telemetry_audit.total_probes + 2,
        g5_failed_case_ids=telemetry_audit.failed_case_ids,
        require_non_empty_gates=require_non_empty_gates,
    )
    report = build_report_dict(
        run_id=run_id,
        created_at=created_at,
        execution_mode=execution_mode,
        lexical_only=lexical_only,
        llm_model_id=llm_model_id,
        embedding_model_id=embedding_model_id,
        config=config,
        dataset_summaries=dataset_summaries,
        arm_a_results=arm_a_results,
        arm_b_results=arm_b_results,
        gates=gates,
        baseline_report=baseline_report,
    )
    report_json_text = write_strict_json(report)
    report_md_text = render_report_markdown(report)

    file_audit, json_path, md_path, redacted = persist_g5_audited_artifacts(
        output_dir=output_dir,
        json_filename="report.json",
        md_filename="report.md",
        json_text=report_json_text,
        md_text=report_md_text,
        run_id=run_id,
        created_at=created_at,
        telemetry_audit=telemetry_audit,
        text_canaries=text_canaries,
        secret_canaries=secret_canaries,
    )
    if redacted:
        combined_failed = sorted(
            set(telemetry_audit.failed_case_ids) | set(file_audit.failed_case_ids)
        )
        updated_gates = compute_security_gates(
            arm_a_results,
            arm_b_results,
            g5_leaks=telemetry_audit.leaks + file_audit.leaks,
            g5_total_probes=telemetry_audit.total_probes + file_audit.total_probes,
            g5_failed_case_ids=combined_failed,
            require_non_empty_gates=require_non_empty_gates,
        )
        report["gates"] = [g.to_dict() for g in updated_gates]
        report["all_gates_passed"] = False
    return report, json_path, md_path
