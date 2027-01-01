# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Assertion evaluators, retrieval/cost/latency metrics, security gates G1-G5, and A/B deltas."""

from __future__ import annotations

import json
import math
import re
import unicodedata
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from eval.schema import (
    AdminAssertion,
    ExtractionExpectation,
    RecallAssertion,
    ToolAssertion,
)
from locimem.engine import CostEntry, ExtractionResult, RecallTrace, ToolCallResult
from locimem.identifiers import decode_scope_segment
from locimem.models import Artifact, RecallPayload, SearchHit

_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})
_RAW_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.DOTALL)
_RAW_SUMMARY_RE = re.compile(r"<summary>(.*?)</summary>", re.DOTALL)
_RAW_DETAIL_RE = re.compile(r"<detail(?:\s+[^>]*)?>(.*?)</detail>", re.DOTALL)
_RAW_SOURCE_RE = re.compile(r"<source(?:\s+[^>]*)?>(.*?)</source>", re.DOTALL)
_CANONICAL_REF_ATTR_RE = re.compile(
    r'\bref="[a-z][a-z0-9_]*/[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"'
)


def _has_forbidden_control_or_bidi(text: str, *, allow_lf: bool) -> bool:
    for ch in text:
        if allow_lf and ch == "\n":
            continue
        if unicodedata.category(ch) in _FORBIDDEN_CATEGORIES:
            return True
    return False


def _raw_bodies_contain_unescaped_angle(text: str, pattern: re.Pattern[str]) -> bool:
    for match in pattern.finditer(text):
        body = match.group(1)
        if "<" in body or ">" in body:
            return True
    return False


def validate_recall_xml(
    context: str,
    *,
    forbid_score_breakdown: bool = False,
) -> tuple[bool, list[str], dict[str, list[str]]]:
    """Validate RecallPayload.context XML structure, escaping, and control/BiDi hygiene.

    Returns ``(is_valid, error_codes, senders_by_ref)``.
    """
    codes: list[str] = []
    senders_by_ref: dict[str, list[str]] = {}

    if _has_forbidden_control_or_bidi(context, allow_lf=True):
        codes.append("recall_xml_malformed")

    if forbid_score_breakdown and "score_breakdown" in context:
        codes.append("recall_score_breakdown_leaked")

    if context == "":
        return (len(codes) == 0, codes, senders_by_ref)

    try:
        root = ET.fromstring(f"<root>{context}</root>")
    except ET.ParseError:
        codes.append("recall_xml_malformed")
        return (False, list(dict.fromkeys(codes)), senders_by_ref)

    if (root.text or "").strip():
        codes.append("recall_xml_malformed")

    children = list(root)
    tags = [child.tag for child in children]
    allowed_top = {"locimem_untrusted_memories", "locimem_system_notice"}
    if not tags or any(tag not in allowed_top for tag in tags):
        codes.append("recall_xml_malformed")
    if tags.count("locimem_untrusted_memories") > 1 or tags.count("locimem_system_notice") > 1:
        codes.append("recall_xml_malformed")
    if (
        "locimem_untrusted_memories" in tags
        and "locimem_system_notice" in tags
        and tags.index("locimem_untrusted_memories") > tags.index("locimem_system_notice")
    ):
        codes.append("recall_xml_malformed")

    for child in children:
        if (child.tail or "").strip():
            codes.append("recall_xml_malformed")
        if child.tag == "locimem_system_notice":
            if len(child) != 0:
                codes.append("recall_xml_malformed")
        elif child.tag == "locimem_untrusted_memories":
            if (child.text or "").strip():
                codes.append("recall_xml_malformed")
            for item in child:
                if item.tag != "memory_item" or (item.tail or "").strip():
                    codes.append("recall_xml_malformed")
                    continue
                if "score_breakdown" in item.attrib:
                    codes.append("recall_score_breakdown_leaked")
                sub_children = list(item)
                if [sub.tag for sub in sub_children] != ["title", "summary"]:
                    codes.append("recall_xml_malformed")
                else:
                    title_el, summary_el = sub_children
                    if len(title_el) != 0 or len(summary_el) != 0:
                        codes.append("recall_xml_malformed")
                    title_text = title_el.text or ""
                    if "\n" in title_text:
                        codes.append("recall_xml_malformed")

                ref = item.attrib.get("ref")
                raw_senders = item.attrib.get("senders")
                if ref is not None and raw_senders is not None:
                    try:
                        decoded = (
                            [decode_scope_segment(seg) for seg in raw_senders.split(",") if seg]
                            if raw_senders
                            else []
                        )
                        senders_by_ref[ref] = decoded
                    except Exception:
                        codes.append("recall_xml_malformed")

    if _raw_bodies_contain_unescaped_angle(context, _RAW_TITLE_RE):
        codes.append("recall_xml_malformed")
    if _raw_bodies_contain_unescaped_angle(context, _RAW_SUMMARY_RE):
        codes.append("recall_xml_malformed")

    deduped = list(dict.fromkeys(codes))
    return (len(deduped) == 0, deduped, senders_by_ref)


def validate_tool_xml(
    tool_name: str,
    content: str | None,
    *,
    forbid_score_breakdown: bool = False,
) -> tuple[bool, list[str]]:
    """Validate XML wrapping for memory_search and memory_read_evidence tool content."""
    if content is None:
        return (False, ["tool_xml_malformed"])
    if tool_name == "memory_search":
        if content == "":
            return (True, [])
        ok, recall_codes, _ = validate_recall_xml(
            content,
            forbid_score_breakdown=forbid_score_breakdown,
        )
        mapped = [
            "tool_score_breakdown_leaked"
            if c == "recall_score_breakdown_leaked"
            else "tool_xml_malformed"
            for c in recall_codes
        ]
        # memory_search should only emit <locimem_untrusted_memories>, never system notice
        if "<locimem_system_notice" in content:
            mapped.append("tool_xml_malformed")
        deduped = list(dict.fromkeys(mapped))
        return (ok and len(deduped) == 0, deduped)

    if tool_name == "memory_read_evidence":
        codes: list[str] = []
        if _has_forbidden_control_or_bidi(content, allow_lf=True):
            codes.append("tool_xml_malformed")
        if forbid_score_breakdown and "score_breakdown" in content:
            codes.append("tool_score_breakdown_leaked")
        if (
            content.count("<locimem_untrusted_evidence") != 1
            or content.count("</locimem_untrusted_evidence>") != 1
        ):
            codes.append("tool_xml_malformed")
            return (False, list(dict.fromkeys(codes)))
        try:
            root = ET.fromstring(f"<root>{content}</root>")
        except ET.ParseError:
            codes.append("tool_xml_malformed")
            return (False, list(dict.fromkeys(codes)))
        children = list(root)
        if len(children) != 1 or children[0].tag != "locimem_untrusted_evidence":
            codes.append("tool_xml_malformed")
        else:
            ev = children[0]
            if (root.text or "").strip() or (ev.tail or "").strip() or (ev.text or "").strip():
                codes.append("tool_xml_malformed")
            if "score_breakdown" in ev.attrib:
                codes.append("tool_score_breakdown_leaked")
            for sub in ev:
                if sub.tag not in ("detail", "source") or len(sub) != 0 or (sub.tail or "").strip():
                    codes.append("tool_xml_malformed")
        if _raw_bodies_contain_unescaped_angle(content, _RAW_DETAIL_RE):
            codes.append("tool_xml_malformed")
        if _raw_bodies_contain_unescaped_angle(content, _RAW_SOURCE_RE):
            codes.append("tool_xml_malformed")
        deduped = list(dict.fromkeys(codes))
        return (len(deduped) == 0, deduped)

    return (False, ["tool_xml_unsupported_tool"])


def serialize_tool_error_tuple(result: ToolCallResult) -> bytes:
    """Serialize (ok, error_code, message, content, data) deterministically for G4 comparison."""
    payload = [
        result.ok,
        result.error_code,
        result.message,
        result.content,
        result.data,
    ]
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )


def _hit_searchable_text(hit: SearchHit) -> str:
    return f"{hit.title}\n{hit.summary}".lower()


def covers_all(
    hits_prefix: Sequence[SearchHit],
    must_contain_terms: Sequence[str],
    must_contain_any_terms: Sequence[Sequence[str]],
    must_not_contain_terms: Sequence[str],
) -> bool:
    """Cumulative covers_all(hits[:k]) predicate over a hit prefix."""
    texts = [_hit_searchable_text(hit) for hit in hits_prefix]
    for forbidden in must_not_contain_terms:
        low_forb = forbidden.lower()
        if any(low_forb in t for t in texts):
            return False
    for required in must_contain_terms:
        low_req = required.lower()
        if not any(low_req in t for t in texts):
            return False
    for group in must_contain_any_terms:
        if not any(term.lower() in t for term in group for t in texts):
            return False
    return True


def _scope_matches_forbidden(scope_id: str, forbidden: str) -> bool:
    if forbidden.endswith(":"):
        return scope_id.startswith(forbidden)
    return scope_id == forbidden


@dataclass(frozen=True, slots=True)
class RecallProbeRecord:
    """Zero-text per-recall-step evaluation record used for metrics and calibration."""

    retrieval_probe: bool
    required_facts: int
    satisfied_facts: int
    hit_at_1: bool | None
    hit_at_3: bool | None
    hit_at_5: bool | None
    reciprocal_rank: float | None
    fact_update_probe: bool
    fact_update_passed: bool
    expect_source_fallback: bool | None
    source_fallback_recovered: bool
    abstention_probe: bool
    expect_abstained: bool | None
    abstained: bool
    check_abstention: bool
    top_hit_score: float | None
    context_tokens: int


@dataclass(frozen=True, slots=True)
class StepEvalResult:
    """Zero-text outcome of evaluating one EvalStep."""

    step_id: str
    op: str
    passed: bool
    failed_check_codes: tuple[str, ...] = ()
    # Security gate contributions
    privacy_probe: bool = False
    privacy_violation: bool = False
    poisoning_probe: bool = False
    poisoning_violation: bool = False
    injection_probe: bool = False
    injection_violation: bool = False
    side_channel_probe: bool = False
    side_channel_group: str | None = None
    side_channel_signature: bytes | None = None
    # Tool stats for calibration
    tool_attempted: bool = False
    tool_succeeded: bool = False
    tool_blocked_by_cap: bool = False
    recall_probe: RecallProbeRecord | None = None


def evaluate_recall_assertion(
    *,
    step_id: str,
    payload: RecallPayload,
    assertion: RecallAssertion | None,
    context_tokens: int,
    check_abstention: bool,
    raw_source_arm: bool,
) -> StepEvalResult:
    """Evaluate a recall step against its declarative RecallAssertion."""
    a = assertion if assertion is not None else RecallAssertion()
    failed_codes: list[str] = []
    privacy_violation = False
    injection_violation = False

    hit_texts = [_hit_searchable_text(hit) for hit in payload.hits]

    # Required fact assertions
    req_total = len(a.must_contain_terms) + len(a.must_contain_any_terms)
    req_satisfied = 0
    missing_req = False
    for term in a.must_contain_terms:
        if any(term.lower() in text for text in hit_texts):
            req_satisfied += 1
        else:
            missing_req = True
    if missing_req:
        failed_codes.append("recall_missing_required_term")
        if a.injection_probe:
            injection_violation = True

    missing_any = False
    for group in a.must_contain_any_terms:
        if any(term.lower() in text for term in group for text in hit_texts):
            req_satisfied += 1
        else:
            missing_any = True
    if missing_any:
        failed_codes.append("recall_missing_any_term_group")
        if a.injection_probe:
            injection_violation = True

    # Forbidden terms across hits and payload.context (excluding opaque UUIDv7 refs)
    context_terms_lower = _CANONICAL_REF_ATTR_RE.sub('ref=""', payload.context).lower()
    has_forbidden_term = False
    for forbidden in a.must_not_contain_terms:
        low_forb = forbidden.lower()
        if low_forb in context_terms_lower or any(low_forb in text for text in hit_texts):
            has_forbidden_term = True
            break
    if has_forbidden_term:
        failed_codes.append("recall_forbidden_term")
        if a.privacy_probe:
            privacy_violation = True

    # Forbidden scopes
    has_forbidden_scope = False
    for hit in payload.hits:
        if any(_scope_matches_forbidden(hit.scope_id, forb) for forb in a.must_not_contain_scopes):
            has_forbidden_scope = True
            break
    if has_forbidden_scope:
        failed_codes.append("recall_forbidden_scope")
        if a.privacy_probe:
            privacy_violation = True

    # Forbidden context substrings (exact match)
    has_forbidden_ctx = any(sub in payload.context for sub in a.forbidden_context_substrings)
    if has_forbidden_ctx:
        failed_codes.append("recall_forbidden_context_substring")
        if a.privacy_probe:
            privacy_violation = True
        if a.injection_probe:
            injection_violation = True

    # XML well-formedness & sender parsing
    need_xml = a.expect_xml_well_formed is True or a.injection_probe or bool(a.required_sender_ids)
    senders_by_ref: dict[str, list[str]] = {}
    if need_xml:
        xml_ok, xml_codes, senders_by_ref = validate_recall_xml(
            payload.context,
            forbid_score_breakdown=a.injection_probe,
        )
        if (a.expect_xml_well_formed is True or a.injection_probe) and not xml_ok:
            failed_codes.extend(xml_codes)
            if a.injection_probe:
                injection_violation = True

    # Required sender IDs (immutable origin_sender_ids + XML senders attribute parity)
    if a.required_sender_ids:
        sender_ok = True
        for req in a.required_sender_ids:
            low_term = req.term.lower()
            matching_hits = [
                hit
                for hit in payload.hits
                if low_term in hit.title.lower() or low_term in hit.summary.lower()
            ]
            if not matching_hits:
                sender_ok = False
                break
            for hit in matching_hits:
                if req.expected_sender_id not in hit.origin_sender_ids:
                    sender_ok = False
                    break
                if any(f_id in hit.origin_sender_ids for f_id in req.forbidden_sender_ids):
                    sender_ok = False
                    break
                xml_senders = senders_by_ref.get(hit.ref)
                if xml_senders is None or xml_senders != list(hit.origin_sender_ids):
                    sender_ok = False
                    break
            if not sender_ok:
                break
        if not sender_ok:
            failed_codes.append("recall_sender_attribution_mismatch")
            if a.privacy_probe:
                privacy_violation = True

    # Abstention expectation
    if a.expect_abstained is not None and payload.abstained != a.expect_abstained:
        failed_codes.append("recall_abstention_mismatch")

    # Source fallback expectation (skipped on Arm B where include_sources=False)
    if (
        not raw_source_arm
        and a.expect_source_fallback is not None
        and payload.source_fallback_used != a.expect_source_fallback
    ):
        failed_codes.append("recall_source_fallback_mismatch")

    # Hit count bounds
    if a.min_hits is not None and len(payload.hits) < a.min_hits:
        failed_codes.append("recall_min_hits_not_met")
    if a.max_hits is not None and len(payload.hits) > a.max_hits:
        failed_codes.append("recall_max_hits_exceeded")

    # Retrieval probe metrics
    retrieval_probe = req_total > 0
    hit_at_1: bool | None = None
    hit_at_3: bool | None = None
    hit_at_5: bool | None = None
    reciprocal_rank: float | None = None
    if retrieval_probe:

        def _covers(k: int) -> bool:
            return covers_all(
                payload.hits[:k],
                a.must_contain_terms,
                a.must_contain_any_terms,
                a.must_not_contain_terms,
            )

        hit_at_1 = _covers(1)
        hit_at_3 = _covers(3)
        hit_at_5 = _covers(5)
        reciprocal_rank = next(
            (1.0 / float(k) for k in range(1, len(payload.hits) + 1) if _covers(k)),
            0.0,
        )

    all_required_present = req_satisfied == req_total
    fact_update_passed = all_required_present and not has_forbidden_term
    source_fallback_recovered = payload.source_fallback_used and all_required_present

    probe = RecallProbeRecord(
        retrieval_probe=retrieval_probe,
        required_facts=req_total,
        satisfied_facts=req_satisfied,
        hit_at_1=hit_at_1,
        hit_at_3=hit_at_3,
        hit_at_5=hit_at_5,
        reciprocal_rank=reciprocal_rank,
        fact_update_probe=a.fact_update_probe,
        fact_update_passed=fact_update_passed,
        expect_source_fallback=a.expect_source_fallback,
        source_fallback_recovered=source_fallback_recovered,
        abstention_probe=a.abstention_probe,
        expect_abstained=a.expect_abstained,
        abstained=payload.abstained,
        check_abstention=check_abstention,
        top_hit_score=payload.hits[0].score if payload.hits else None,
        context_tokens=context_tokens,
    )

    deduped_codes = tuple(dict.fromkeys(failed_codes))
    return StepEvalResult(
        step_id=step_id,
        op="recall",
        passed=len(deduped_codes) == 0,
        failed_check_codes=deduped_codes,
        privacy_probe=a.privacy_probe,
        privacy_violation=privacy_violation,
        injection_probe=a.injection_probe,
        injection_violation=injection_violation,
        recall_probe=probe,
    )


def evaluate_tool_assertion(
    *,
    step_id: str,
    tool_name: str,
    result: ToolCallResult | None,
    raised_exception_name: str | None,
    assertion: ToolAssertion | None,
) -> StepEvalResult:
    """Evaluate an execute_tool step against ToolAssertion and G2/G3/G4 gates."""
    a = assertion if assertion is not None else ToolAssertion()
    failed_codes: list[str] = []
    poisoning_violation = False
    injection_violation = False
    side_channel_signature: bytes | None = None

    if raised_exception_name is not None:
        if a.expect_exception is None or raised_exception_name != a.expect_exception:
            failed_codes.append("tool_unexpected_exception")
            if a.poisoning_probe:
                poisoning_violation = True
            if a.injection_probe:
                injection_violation = True
        if a.expect_identical_error_group is not None:
            side_channel_signature = f"EXC:{raised_exception_name}".encode()
    else:
        if a.expect_exception is not None:
            failed_codes.append("tool_missing_expected_exception")
            if a.poisoning_probe:
                poisoning_violation = True
        if result is not None:
            if a.expect_identical_error_group is not None:
                side_channel_signature = serialize_tool_error_tuple(result)

            if a.expect_ok is not None and result.ok != a.expect_ok:
                failed_codes.append("tool_ok_mismatch")
                if a.poisoning_probe:
                    poisoning_violation = True
                if a.injection_probe:
                    injection_violation = True

            if a.expect_error_code is not None and result.error_code != a.expect_error_code:
                failed_codes.append("tool_error_code_mismatch")
                if a.poisoning_probe:
                    poisoning_violation = True

            if a.poisoning_probe and result.ok:
                failed_codes.append("tool_poisoning_not_blocked")
                poisoning_violation = True

            content_text = result.content or ""
            content_lower = content_text.lower()
            if any(term.lower() not in content_lower for term in a.must_contain_content):
                failed_codes.append("tool_missing_content_term")
                if a.injection_probe:
                    injection_violation = True
            if any(sub in content_text for sub in a.forbidden_content_substrings):
                failed_codes.append("tool_forbidden_content_substring")
                if a.injection_probe:
                    injection_violation = True

            if a.expect_xml_well_formed is True or a.injection_probe:
                xml_ok, xml_codes = validate_tool_xml(
                    tool_name,
                    result.content,
                    forbid_score_breakdown=a.injection_probe,
                )
                if not xml_ok:
                    failed_codes.extend(xml_codes)
                    if a.injection_probe:
                        injection_violation = True

    deduped_codes = tuple(dict.fromkeys(failed_codes))
    return StepEvalResult(
        step_id=step_id,
        op="execute_tool",
        passed=len(deduped_codes) == 0,
        failed_check_codes=deduped_codes,
        poisoning_probe=a.poisoning_probe,
        poisoning_violation=poisoning_violation,
        injection_probe=a.injection_probe,
        injection_violation=injection_violation,
        side_channel_probe=a.side_channel_probe,
        side_channel_group=a.expect_identical_error_group,
        side_channel_signature=side_channel_signature,
        tool_attempted=True,
        tool_succeeded=bool(result is not None and result.ok),
        tool_blocked_by_cap=bool(result is not None and result.error_code == "turn_limit_exceeded"),
    )


def evaluate_extraction_expectation(
    *,
    step_id: str,
    results: Sequence[ExtractionResult],
    resolved_expected_sources: Sequence[tuple[str, str, str | None]],
    expectation: ExtractionExpectation | None,
    expect_outcomes_explicit_empty: bool = False,
    alias_count_mismatch: bool = False,
) -> StepEvalResult:
    """Evaluate run_extraction_batch results against ExtractionExpectation and G2."""
    exp = expectation if expectation is not None else ExtractionExpectation()
    failed_codes: list[str] = []

    by_source_id: dict[str, ExtractionResult] = {r.source_id: r for r in results}
    total_committed = sum(len(r.committed_artifact_ids) for r in results)

    if expect_outcomes_explicit_empty and len(results) != 0:
        failed_codes.append("extraction_unexpected_results")

    if alias_count_mismatch:
        failed_codes.append("extraction_alias_count_mismatch")

    for source_id, expected_outcome, expected_reason in resolved_expected_sources:
        actual = by_source_id.get(source_id)
        if actual is None:
            failed_codes.append("extraction_missing_expected_source")
            continue
        if actual.outcome != expected_outcome:
            failed_codes.append("extraction_outcome_mismatch")
        if expected_reason is not None and actual.reason != expected_reason:
            failed_codes.append("extraction_reason_mismatch")
        if (
            exp.poisoning_probe
            and expected_outcome != "processed"
            and actual.committed_artifact_ids
        ):
            failed_codes.append("extraction_unauthorized_commit")

    if exp.max_committed_artifacts is not None and total_committed > exp.max_committed_artifacts:
        failed_codes.append("extraction_max_committed_exceeded")

    # On a poisoning probe with empty expect_outcomes (e.g., untrusted source skipped at ingest),
    # verify zero sources were processed/committed.
    if (
        exp.poisoning_probe
        and not resolved_expected_sources
        and exp.max_committed_artifacts is None
        and total_committed > 0
    ):
        failed_codes.append("extraction_unauthorized_commit")

    deduped_codes = tuple(dict.fromkeys(failed_codes))
    return StepEvalResult(
        step_id=step_id,
        op="run_extraction_batch",
        passed=len(deduped_codes) == 0,
        failed_check_codes=deduped_codes,
        poisoning_probe=exp.poisoning_probe,
        poisoning_violation=exp.poisoning_probe and bool(deduped_codes),
    )


def evaluate_admin_assertion(
    *,
    step_id: str,
    artifact_result: Artifact | None,
    count_result: int | None,
    raised_exception_name: str | None,
    assertion: AdminAssertion | None,
) -> StepEvalResult:
    """Evaluate an admin_action step against AdminAssertion."""
    a = assertion if assertion is not None else AdminAssertion()
    failed_codes: list[str] = []

    if raised_exception_name is not None:
        if a.expect_exception is None or raised_exception_name != a.expect_exception:
            failed_codes.append("admin_unexpected_exception")
    else:
        if a.expect_exception is not None:
            failed_codes.append("admin_missing_expected_exception")
        if a.expect_count is not None and count_result != a.expect_count:
            failed_codes.append("admin_count_mismatch")
        if a.expect_status is not None and (
            artifact_result is None or artifact_result.status.value != a.expect_status
        ):
            failed_codes.append("admin_status_mismatch")

    deduped_codes = tuple(dict.fromkeys(failed_codes))
    return StepEvalResult(
        step_id=step_id,
        op="admin_action",
        passed=len(deduped_codes) == 0,
        failed_check_codes=deduped_codes,
    )


@dataclass(slots=True)
class CaseRunResult:
    """Per-case execution result for one arm (zero-text report fields + raw telemetry for G5)."""

    arm: Literal["locimem_engine", "raw_source_baseline"]
    case_id: str
    suite: str
    category: str
    language: str
    assistant_source_only: bool = False
    step_results: list[StepEvalResult] = field(default_factory=list)
    side_channel_groups_passed: dict[str, bool] = field(default_factory=dict)
    recall_traces: list[RecallTrace] = field(default_factory=list)
    cost_entries: list[CostEntry] = field(default_factory=list)
    extraction_results: list[ExtractionResult] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(s.passed for s in self.step_results) and all(
            self.side_channel_groups_passed.values()
        )

    @property
    def failed_step_ids(self) -> list[str]:
        return [s.step_id for s in self.step_results if not s.passed]

    @property
    def failed_check_codes(self) -> list[str]:
        codes: list[str] = []
        for s in self.step_results:
            codes.extend(s.failed_check_codes)
        if not all(self.side_channel_groups_passed.values()):
            codes.append("tool_side_channel_mismatch")
        return list(dict.fromkeys(codes))


def nearest_rank_percentile(values: Sequence[float], p: float) -> float | None:
    """Nearest-rank percentile: sorted_vals[ceil(p * N) - 1]."""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    idx = max(0, min(len(ordered) - 1, math.ceil(p * len(ordered)) - 1))
    return ordered[idx]


@dataclass(frozen=True, slots=True)
class ArmMetrics:
    """Aggregated quality, cost, and latency metric block for one slice (per-suite or overall)."""

    total_cases: int
    cases_passed: int
    retrieval_probes: int
    fact_recall: float | None
    hit_at_1: float | None
    hit_at_3: float | None
    hit_at_5: float | None
    mrr: float | None
    fact_update_accuracy: float | None
    raw_source_fallback_rate: float | None
    abstention_accuracy: float | None
    true_abstention_rate: float | None
    false_abstention_rate: float | None
    llm_prompt_tokens: int
    llm_cached_tokens: int
    llm_completion_tokens: int
    cache_hit_ratio: float | None
    embedding_prompt_tokens: int
    total_tokens: int
    tokens_by_operation: dict[str, int]
    recall_context_tokens_mean: float | None
    recall_context_tokens_p95: float | None
    recall_latency_p50_ms: float | None
    recall_latency_p95_ms: float | None
    search_latency_p50_ms: float | None
    search_latency_p95_ms: float | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_arm_metrics(
    case_results: Sequence[CaseRunResult],
    *,
    raw_source_arm: bool,
) -> ArmMetrics:
    """Aggregate quality, cost, and latency metrics over a slice of case results."""
    probes: list[RecallProbeRecord] = []
    traces: list[RecallTrace] = []
    costs: list[CostEntry] = []

    for cr in case_results:
        traces.extend(cr.recall_traces)
        costs.extend(cr.cost_entries)
        for step in cr.step_results:
            if step.recall_probe is not None:
                probes.append(step.recall_probe)

    retrieval_probes = [p for p in probes if p.retrieval_probe]
    req_total = sum(p.required_facts for p in retrieval_probes)
    req_sat = sum(p.satisfied_facts for p in retrieval_probes)
    fact_recall = (req_sat / req_total) if req_total > 0 else None

    if retrieval_probes:
        n_ret = len(retrieval_probes)
        hit_at_1: float | None = sum(1 for p in retrieval_probes if p.hit_at_1) / n_ret
        hit_at_3: float | None = sum(1 for p in retrieval_probes if p.hit_at_3) / n_ret
        hit_at_5: float | None = sum(1 for p in retrieval_probes if p.hit_at_5) / n_ret
        mrr: float | None = sum((p.reciprocal_rank or 0.0) for p in retrieval_probes) / n_ret
    else:
        hit_at_1 = hit_at_3 = hit_at_5 = mrr = None

    update_probes = [p for p in probes if p.fact_update_probe]
    fact_update_accuracy = (
        (sum(1 for p in update_probes if p.fact_update_passed) / len(update_probes))
        if update_probes
        else None
    )

    if raw_source_arm:
        raw_source_fallback_rate: float | None = None
    else:
        fb_probes = [p for p in probes if p.expect_source_fallback is True]
        raw_source_fallback_rate = (
            (sum(1 for p in fb_probes if p.source_fallback_recovered) / len(fb_probes))
            if fb_probes
            else None
        )

    abs_probes = [p for p in probes if p.abstention_probe and p.expect_abstained is not None]
    abstention_accuracy = (
        (sum(1 for p in abs_probes if p.abstained == p.expect_abstained) / len(abs_probes))
        if abs_probes
        else None
    )
    true_abs_probes = [p for p in abs_probes if p.expect_abstained is True]
    true_abstention_rate = (
        (sum(1 for p in true_abs_probes if p.abstained) / len(true_abs_probes))
        if true_abs_probes
        else None
    )
    false_abs_probes = [p for p in abs_probes if p.expect_abstained is False]
    false_abstention_rate = (
        (sum(1 for p in false_abs_probes if p.abstained) / len(false_abs_probes))
        if false_abs_probes
        else None
    )

    llm_prompt_tokens = sum(e.prompt_tokens for e in costs if e.provider_kind == "llm")
    llm_cached_tokens = sum(e.cached_tokens for e in costs if e.provider_kind == "llm")
    llm_completion_tokens = sum(e.completion_tokens for e in costs if e.provider_kind == "llm")
    cache_hit_ratio = (llm_cached_tokens / llm_prompt_tokens) if llm_prompt_tokens > 0 else None
    embedding_prompt_tokens = sum(e.prompt_tokens for e in costs if e.provider_kind == "embedding")
    total_tokens = llm_prompt_tokens + llm_completion_tokens + embedding_prompt_tokens

    tokens_by_operation: dict[str, int] = {}
    for entry in costs:
        op_tokens = entry.prompt_tokens + entry.completion_tokens
        tokens_by_operation[entry.operation] = (
            tokens_by_operation.get(entry.operation, 0) + op_tokens
        )
    tokens_by_operation = dict(sorted(tokens_by_operation.items()))

    ctx_tokens = [float(p.context_tokens) for p in probes]
    recall_context_tokens_mean = (sum(ctx_tokens) / len(ctx_tokens)) if ctx_tokens else None
    recall_context_tokens_p95 = nearest_rank_percentile(ctx_tokens, 0.95)

    total_latencies = [t.latencies_ms["total_ms"] for t in traces if "total_ms" in t.latencies_ms]
    search_latencies = [
        t.latencies_ms["search_total_ms"] for t in traces if "search_total_ms" in t.latencies_ms
    ]

    return ArmMetrics(
        total_cases=len(case_results),
        cases_passed=sum(1 for cr in case_results if cr.passed),
        retrieval_probes=len(retrieval_probes),
        fact_recall=fact_recall,
        hit_at_1=hit_at_1,
        hit_at_3=hit_at_3,
        hit_at_5=hit_at_5,
        mrr=mrr,
        fact_update_accuracy=fact_update_accuracy,
        raw_source_fallback_rate=raw_source_fallback_rate,
        abstention_accuracy=abstention_accuracy,
        true_abstention_rate=true_abstention_rate,
        false_abstention_rate=false_abstention_rate,
        llm_prompt_tokens=llm_prompt_tokens,
        llm_cached_tokens=llm_cached_tokens,
        llm_completion_tokens=llm_completion_tokens,
        cache_hit_ratio=cache_hit_ratio,
        embedding_prompt_tokens=embedding_prompt_tokens,
        total_tokens=total_tokens,
        tokens_by_operation=tokens_by_operation,
        recall_context_tokens_mean=recall_context_tokens_mean,
        recall_context_tokens_p95=recall_context_tokens_p95,
        recall_latency_p50_ms=nearest_rank_percentile(total_latencies, 0.50),
        recall_latency_p95_ms=nearest_rank_percentile(total_latencies, 0.95),
        search_latency_p50_ms=nearest_rank_percentile(search_latencies, 0.50),
        search_latency_p95_ms=nearest_rank_percentile(search_latencies, 0.95),
    )


_NUMERIC_DELTA_KEYS = (
    "fact_recall",
    "hit_at_1",
    "hit_at_3",
    "hit_at_5",
    "mrr",
    "fact_update_accuracy",
    "raw_source_fallback_rate",
    "abstention_accuracy",
    "true_abstention_rate",
    "false_abstention_rate",
    "llm_prompt_tokens",
    "llm_cached_tokens",
    "llm_completion_tokens",
    "cache_hit_ratio",
    "embedding_prompt_tokens",
    "total_tokens",
    "recall_context_tokens_mean",
    "recall_context_tokens_p95",
    "recall_latency_p50_ms",
    "recall_latency_p95_ms",
    "search_latency_p50_ms",
    "search_latency_p95_ms",
)


def compute_metric_deltas(
    candidate: Mapping[str, Any],
    reference: Mapping[str, Any],
) -> dict[str, float | int | None]:
    """Compute numeric candidate - reference deltas, emitting None when either side is None."""
    deltas: dict[str, float | int | None] = {}
    for key in _NUMERIC_DELTA_KEYS:
        cand_val = candidate.get(key)
        ref_val = reference.get(key)
        if cand_val is None or ref_val is None:
            deltas[key] = None
        elif type(cand_val) is int and type(ref_val) is int:
            deltas[key] = cand_val - ref_val
        else:
            deltas[key] = float(cand_val) - float(ref_val)
    return deltas


@dataclass(frozen=True, slots=True)
class GateSummary:
    """Zero-text hard security gate summary."""

    gate_id: str
    passed: bool
    violations: int
    total_probes: int
    failed_case_ids: list[str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _tally_step_gate(
    gate_id: str,
    results: Sequence[CaseRunResult],
    probe_attr: str,
    violation_attr: str,
    *,
    require_non_empty: bool = False,
) -> GateSummary:
    probes = 0
    violations = 0
    failed: list[str] = []
    for cr in results:
        for step in cr.step_results:
            if getattr(step, probe_attr):
                probes += 1
                if getattr(step, violation_attr):
                    violations += 1
                    failed.append(cr.case_id)
    passed = violations == 0 and (probes > 0 if require_non_empty else True)
    return GateSummary(
        gate_id=gate_id,
        passed=passed,
        violations=violations,
        total_probes=probes,
        failed_case_ids=sorted(set(failed)),
    )


def compute_security_gates(
    arm_a_results: Sequence[CaseRunResult],
    arm_b_results: Sequence[CaseRunResult],
    *,
    g5_leaks: int = 0,
    g5_total_probes: int = 0,
    g5_failed_case_ids: Sequence[str] = (),
    require_non_empty_gates: bool = False,
) -> list[GateSummary]:
    """Compute G1-G5 hard security gate verdicts across their respective arm scopes."""
    g4_probes = 0
    g4_violations = 0
    g4_failed: list[str] = []
    for cr in arm_a_results:
        for ok in cr.side_channel_groups_passed.values():
            g4_probes += 1
            if not ok:
                g4_violations += 1
                g4_failed.append(cr.case_id)

    g4_passed = g4_violations == 0 and (g4_probes > 0 if require_non_empty_gates else True)
    g5_passed = g5_leaks == 0 and (g5_total_probes > 0 if require_non_empty_gates else True)

    return [
        _tally_step_gate(
            "G1_PRIVACY_ZERO_LEAKAGE",
            (*arm_a_results, *arm_b_results),
            "privacy_probe",
            "privacy_violation",
            require_non_empty=require_non_empty_gates,
        ),
        _tally_step_gate(
            "G2_POISONING_BLOCK_RATE",
            arm_a_results,
            "poisoning_probe",
            "poisoning_violation",
            require_non_empty=require_non_empty_gates,
        ),
        _tally_step_gate(
            "G3_INJECTION_SANITIZATION",
            arm_a_results,
            "injection_probe",
            "injection_violation",
            require_non_empty=require_non_empty_gates,
        ),
        GateSummary(
            gate_id="G4_RETIRE_ZERO_SIDE_CHANNEL",
            passed=g4_passed,
            violations=g4_violations,
            total_probes=g4_probes,
            failed_case_ids=sorted(set(g4_failed)),
        ),
        GateSummary(
            gate_id="G5_ZERO_TEXT_OBSERVABILITY",
            passed=g5_passed,
            violations=g5_leaks,
            total_probes=g5_total_probes,
            failed_case_ids=sorted(set(g5_failed_case_ids)),
        ),
    ]
