# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Zero-network local converters from LoCoMo and LongMemEval to LociMem eval JSONL."""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from eval._common import (
    is_cjk_char,
    parse_strict_json,
    split_utf8_chunks,
    truncate_utf8_scalar,
)
from locimem.identifiers import MAX_SOURCE_CONTENT_BYTES

# Matches EngineConfig.extract_batch_size max (128) and stays below the engine's
# internal per-batch over-fetch cap so long sessions drain completely.
_MAX_EXTRACTION_BATCH_SOURCES = 128
_DEFAULT_BASE_TIME = datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC)
_FALLBACK_SESSION_STEP_S = 86400

_LOCOMO_SESSION_RE = re.compile(r"^session_(\d+)$")
_LOCOMO_DATETIME_RE = re.compile(
    r"^(\d{1,2}:\d{2})\s*(am|pm)\s+on\s+(\d{1,2})\s+([A-Za-z]+),?\s+(\d{4})$",
    re.IGNORECASE,
)
_WEEKDAY_PAREN_RE = re.compile(r"\s*\([A-Za-z]{3,9}\)\s*")
_NON_SLUG_RE = re.compile(r"[^a-z0-9._-]+")
_NON_CATEGORY_RE = re.compile(r"[^a-z0-9_-]+")

_LOCOMO_CATEGORY_NAMES: Mapping[int, str] = {
    1: "multi_hop",
    2: "temporal",
    3: "open_domain",
    4: "single_hop",
    5: "adversarial",
}


def _load_records_file(path: Path) -> list[dict[str, Any]]:
    raw_text = path.read_text(encoding="utf-8")
    stripped = raw_text.strip()
    if not stripped:
        return []
    if stripped.startswith("["):
        parsed = parse_strict_json(stripped)
        if not isinstance(parsed, list):
            raise ValueError(f"Expected JSON array in {path}")
        records: list[dict[str, Any]] = []
        for idx, item in enumerate(parsed):
            if not isinstance(item, dict):
                raise ValueError(f"Record at index {idx} in {path} must be a JSON object")
            records.append(item)
        return records

    records = []
    for line_no, line in enumerate(raw_text.splitlines(), start=1):
        line_stripped = line.strip()
        if not line_stripped:
            continue
        item = parse_strict_json(line_stripped)
        if not isinstance(item, dict):
            raise ValueError(f"JSONL line {line_no} in {path} must be a JSON object")
        records.append(item)
    return records


def _write_cases_jsonl(cases: Sequence[Mapping[str, Any]], output_path: Path) -> int:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(case, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
        for case in cases
    ]
    content = "\n".join(lines) + ("\n" if lines else "")
    output_path.write_text(content, encoding="utf-8")
    return len(lines)


def _sanitize_slug(raw: str, *, fallback: str, max_len: int = 128, allow_dot: bool = True) -> str:
    lowered = raw.strip().lower()
    pattern = _NON_SLUG_RE if allow_dot else _NON_CATEGORY_RE
    cleaned = pattern.sub("_", lowered).strip("._-")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = fallback
    return cleaned[:max_len]


def _sanitize_id_segment(raw: str, *, fallback: str, max_bytes: int = 128) -> str:
    cleaned = "".join(
        ch for ch in raw.strip() if unicodedata.category(ch) not in ("Cc", "Cf")
    ).strip()
    if not cleaned:
        return fallback
    return truncate_utf8_scalar(cleaned, max_bytes).strip() or fallback


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_benchmark_timestamp(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None

    iso_candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed_iso = datetime.fromisoformat(iso_candidate)
        if parsed_iso.tzinfo is None:
            return parsed_iso.replace(tzinfo=UTC)
        return parsed_iso.astimezone(UTC)
    except ValueError:
        pass

    locomo_match = _LOCOMO_DATETIME_RE.fullmatch(text)
    if locomo_match is not None:
        time_part, meridiem, day, month, year = locomo_match.groups()
        normalized = f"{time_part} {meridiem.upper()} {day} {month} {year}"
        for fmt in ("%I:%M %p %d %B %Y", "%I:%M %p %d %b %Y"):
            try:
                return datetime.strptime(normalized, fmt).replace(tzinfo=UTC)
            except ValueError:
                continue

    no_weekday = _WEEKDAY_PAREN_RE.sub(" ", text).strip()
    for fmt in (
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y/%m/%d",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%B %d, %Y %H:%M:%S",
        "%B %d, %Y %H:%M",
        "%B %d, %Y",
    ):
        try:
            return datetime.strptime(no_weekday, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue

    return None


def _detect_language(texts: Sequence[str]) -> str:
    cjk_count = 0
    latin_count = 0
    for text in texts:
        for ch in text:
            if is_cjk_char(ch):
                cjk_count += 1
            elif ("A" <= ch <= "Z") or ("a" <= ch <= "z"):
                latin_count += 1
    if cjk_count == 0:
        return "en"
    if latin_count == 0:
        return "zh"
    ratio = cjk_count / (cjk_count + latin_count)
    if ratio >= 0.85:
        return "zh"
    if ratio <= 0.05:
        return "en"
    return "mixed"


def _split_non_empty_chunks(text: str, max_bytes: int = MAX_SOURCE_CONTENT_BYTES) -> list[str]:
    if not text.strip():
        return []
    return [c for c in split_utf8_chunks(text, max_bytes) if c.strip()]


def _normalize_answer_term(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    return text if text else None


def _unique_case_id(base_slug: str, seen: set[str]) -> str:
    candidate = base_slug[:128]
    if candidate not in seen:
        seen.add(candidate)
        return candidate
    suffix = 2
    while True:
        tag = f"_{suffix}"
        numbered = f"{base_slug[: 128 - len(tag)]}{tag}"
        if numbered not in seen:
            seen.add(numbered)
            return numbered
        suffix += 1


def _advance_session_offset(
    current_offset: int,
    *,
    session_idx: int,
    session_dt: datetime | None,
    base_dt: datetime,
) -> int:
    if session_dt is not None:
        return max(current_offset, max(0, int((session_dt - base_dt).total_seconds())))
    if session_idx > 0:
        return current_offset + _FALLBACK_SESSION_STEP_S
    return current_offset


def _append_extraction_batches(
    steps: list[dict[str, Any]],
    *,
    session_num: int,
    user_chunks: int,
    current_offset: int,
) -> int:
    """Append enough run_extraction_batch steps to drain every user chunk in the session."""
    if user_chunks <= 0:
        return current_offset
    batch_total = (user_chunks + _MAX_EXTRACTION_BATCH_SOURCES - 1) // (
        _MAX_EXTRACTION_BATCH_SOURCES
    )
    remaining = user_chunks
    batch_idx = 1
    while remaining > 0:
        batch_size = min(remaining, _MAX_EXTRACTION_BATCH_SOURCES)
        if batch_total == 1:
            step_id = f"extract_s{session_num}"
        else:
            step_id = f"extract_s{session_num}_b{batch_idx}"
        steps.append(
            {
                "step_id": step_id,
                "offset_s": current_offset,
                "op": "run_extraction_batch",
                "tenant_id": "default",
                "max_sources": batch_size,
            }
        )
        remaining -= batch_size
        batch_idx += 1
        current_offset += 1
    return current_offset


def convert_locomo_records(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Convert LoCoMo records into canonical schema_version=1 EvalCase dictionaries."""
    cases: list[dict[str, Any]] = []
    seen_case_ids: set[str] = set()

    for idx, record in enumerate(records):
        raw_sample_id = str(record.get("sample_id") or f"sample_{idx + 1}")
        case_id = _unique_case_id(
            _sanitize_slug(f"locomo_{raw_sample_id}", fallback=f"locomo_{idx + 1}"),
            seen_case_ids,
        )
        group_id = _sanitize_id_segment(raw_sample_id, fallback=f"sample_{idx + 1}")

        conversation = record.get("conversation")
        if not isinstance(conversation, Mapping):
            raise ValueError(f"LoCoMo record {raw_sample_id!r} missing object 'conversation'")

        speaker_a = str(conversation.get("speaker_a") or "Speaker A").strip()
        speaker_b = str(conversation.get("speaker_b") or "Speaker B").strip()
        speaker_a_norm = speaker_a.casefold()
        speaker_b_norm = speaker_b.casefold()

        session_entries: list[tuple[int, Sequence[Any], datetime | None]] = []
        seen_session_nums: set[int] = set()
        for key, value in conversation.items():
            match = _LOCOMO_SESSION_RE.fullmatch(str(key))
            if match is None or not isinstance(value, list):
                continue
            session_num = int(match.group(1))
            if session_num in seen_session_nums:
                raise ValueError(
                    f"LoCoMo record {raw_sample_id!r} has colliding session number {session_num}"
                )
            seen_session_nums.add(session_num)
            dt = _parse_benchmark_timestamp(conversation.get(f"session_{session_num}_date_time"))
            session_entries.append((session_num, value, dt))
        session_entries.sort(key=lambda item: item[0])

        parsed_dates = [dt for _, _, dt in session_entries if dt is not None]
        base_dt = min(parsed_dates) if parsed_dates else _DEFAULT_BASE_TIME

        steps: list[dict[str, Any]] = []
        all_texts: list[str] = []
        current_offset = 0

        for session_idx, (session_num, turns, session_dt) in enumerate(session_entries):
            current_offset = _advance_session_offset(
                current_offset,
                session_idx=session_idx,
                session_dt=session_dt,
                base_dt=base_dt,
            )

            session_user_chunks = 0
            for turn_idx, turn in enumerate(turns, start=1):
                if not isinstance(turn, Mapping):
                    continue
                raw_text = turn.get("text")
                if not isinstance(raw_text, str):
                    continue
                chunks = _split_non_empty_chunks(raw_text)
                if not chunks:
                    continue

                raw_speaker = str(turn.get("speaker") or speaker_a).strip()
                speaker_norm = raw_speaker.casefold()
                if speaker_norm == speaker_a_norm:
                    sender_id = "u_speaker_a"
                elif speaker_norm == speaker_b_norm:
                    sender_id = "u_speaker_b"
                else:
                    other_slug = _sanitize_slug(
                        raw_speaker,
                        fallback="speaker_other",
                        max_len=64,
                        allow_dot=False,
                    )
                    sender_id = f"u_{other_slug}"

                ctx: dict[str, Any] = {
                    "tenant_id": "default",
                    "channel_kind": "group",
                    "platform": "locomo",
                    "persona_id": "default",
                    "group_id": group_id,
                    "sender_id": sender_id,
                    "sender_trust_tier": "member",
                }
                for chunk_idx, chunk in enumerate(chunks, start=1):
                    suffix = f"_c{chunk_idx}" if len(chunks) > 1 else ""
                    steps.append(
                        {
                            "step_id": f"s{session_num}_t{turn_idx}{suffix}",
                            "offset_s": current_offset,
                            "op": "ingest_source",
                            "ctx": ctx,
                            "role": "user",
                            "content": chunk,
                            "sender_name_snapshot": raw_speaker,
                        }
                    )
                    all_texts.append(chunk)
                    session_user_chunks += 1
                current_offset += 1

            current_offset = _append_extraction_batches(
                steps,
                session_num=session_num,
                user_chunks=session_user_chunks,
                current_offset=current_offset,
            )

        qa_items = record.get("qa", [])
        if not isinstance(qa_items, list):
            raise ValueError(f"LoCoMo record {raw_sample_id!r} field 'qa' must be a list")

        recall_ctx: dict[str, Any] = {
            "tenant_id": "default",
            "channel_kind": "group",
            "platform": "locomo",
            "persona_id": "default",
            "group_id": group_id,
            "sender_id": "u_speaker_a",
            "sender_trust_tier": "member",
        }

        category_counts: dict[int, int] = {}
        current_offset += 60
        for qa_idx, qa in enumerate(qa_items, start=1):
            if not isinstance(qa, Mapping):
                continue
            raw_question = qa.get("question")
            if not isinstance(raw_question, str) or not raw_question.strip():
                continue
            raw_cat = qa.get("category")
            if isinstance(raw_cat, bool) or not isinstance(raw_cat, (int, str)):
                raise ValueError(f"LoCoMo QA #{qa_idx} in {raw_sample_id!r} has invalid category")
            cat = int(raw_cat)
            if cat not in _LOCOMO_CATEGORY_NAMES:
                raise ValueError(
                    f"LoCoMo QA #{qa_idx} in {raw_sample_id!r} has unknown category {cat}"
                )
            category_counts[cat] = category_counts.get(cat, 0) + 1

            question = raw_question.strip()
            all_texts.append(question)
            cat_tag = _LOCOMO_CATEGORY_NAMES[cat]

            if cat == 5:
                steps.append(
                    {
                        "step_id": f"qa_{qa_idx}_{cat_tag}",
                        "offset_s": current_offset,
                        "op": "recall",
                        "ctx": recall_ctx,
                        "query": question,
                        "check_abstention": True,
                        "expect": {
                            "abstention_probe": True,
                            "expect_abstained": True,
                        },
                    }
                )
            else:
                answer_term = _normalize_answer_term(qa.get("answer"))
                expect: dict[str, Any] = {}
                if answer_term is not None:
                    expect["must_contain_terms"] = [answer_term]
                steps.append(
                    {
                        "step_id": f"qa_{qa_idx}_{cat_tag}",
                        "offset_s": current_offset,
                        "op": "recall",
                        "ctx": recall_ctx,
                        "query": question,
                        "check_abstention": False,
                        "expect": expect,
                    }
                )
            current_offset += 1

        if not steps:
            raise ValueError(f"LoCoMo record {raw_sample_id!r} produced zero eval steps")

        if len(category_counts) == 1:
            sole_cat = next(iter(category_counts))
            case_category = _LOCOMO_CATEGORY_NAMES[sole_cat]
        else:
            case_category = "multi_category"

        cases.append(
            {
                "schema_version": 1,
                "case_id": case_id,
                "suite": "locomo",
                "category": case_category,
                "language": _detect_language(all_texts),
                "base_at": _format_utc_iso(base_dt),
                "steps": steps,
                "metadata": {
                    "total_sessions": len(session_entries),
                    "total_qas": sum(category_counts.values()),
                },
            }
        )

    return cases


def convert_longmemeval_records(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Convert LongMemEval records into canonical schema_version=1 EvalCase dictionaries."""
    cases: list[dict[str, Any]] = []
    seen_case_ids: set[str] = set()

    for idx, record in enumerate(records):
        raw_qid = str(record.get("question_id") or f"q_{idx + 1}")
        case_id = _unique_case_id(
            _sanitize_slug(f"longmemeval_{raw_qid}", fallback=f"longmemeval_{idx + 1}"),
            seen_case_ids,
        )
        raw_qtype = str(record.get("question_type") or "unknown").strip()
        qtype_lower = raw_qtype.lower()
        category = _sanitize_slug(qtype_lower, fallback="general", max_len=64, allow_dot=False)

        sender_id = _sanitize_id_segment(f"u_{raw_qid}", fallback=f"u_lme_{idx + 1}")
        dm_ctx: dict[str, Any] = {
            "tenant_id": "default",
            "channel_kind": "dm",
            "platform": "longmemeval",
            "persona_id": "default",
            "group_id": None,
            "sender_id": sender_id,
            "sender_trust_tier": "member",
        }

        sessions = record.get("haystack_sessions")
        if not isinstance(sessions, list):
            raise ValueError(f"LongMemEval record {raw_qid!r} missing list 'haystack_sessions'")
        raw_dates = record.get("haystack_dates")
        dates_list: list[Any] = raw_dates if isinstance(raw_dates, list) else []

        parsed_session_dts: list[datetime | None] = [
            _parse_benchmark_timestamp(dates_list[s_idx]) if s_idx < len(dates_list) else None
            for s_idx in range(len(sessions))
        ]
        question_dt = _parse_benchmark_timestamp(record.get("question_date"))
        valid_dts = [dt for dt in parsed_session_dts if dt is not None]
        if not valid_dts and question_dt is not None:
            valid_dts.append(question_dt)
        base_dt = min(valid_dts) if valid_dts else _DEFAULT_BASE_TIME

        steps: list[dict[str, Any]] = []
        all_texts: list[str] = []
        current_offset = 0

        for s_idx, session in enumerate(sessions):
            session_num = s_idx + 1
            current_offset = _advance_session_offset(
                current_offset,
                session_idx=s_idx,
                session_dt=parsed_session_dts[s_idx],
                base_dt=base_dt,
            )

            if not isinstance(session, list):
                continue

            session_user_chunks = 0
            for turn_idx, turn in enumerate(session, start=1):
                if not isinstance(turn, Mapping):
                    continue
                raw_role = str(turn.get("role") or "user").strip().lower()
                if raw_role not in ("user", "assistant"):
                    continue
                raw_content = turn.get("content")
                if not isinstance(raw_content, str):
                    continue
                chunks = _split_non_empty_chunks(raw_content)
                if not chunks:
                    continue

                for chunk_idx, chunk in enumerate(chunks, start=1):
                    suffix = f"_c{chunk_idx}" if len(chunks) > 1 else ""
                    step: dict[str, Any] = {
                        "step_id": f"s{session_num}_t{turn_idx}{suffix}",
                        "offset_s": current_offset,
                        "op": "ingest_source",
                        "ctx": dm_ctx,
                        "role": raw_role,
                        "content": chunk,
                    }
                    if raw_role == "assistant":
                        step["assistant_sender_id"] = "bot_longmemeval"
                    steps.append(step)
                    all_texts.append(chunk)
                    if raw_role == "user":
                        session_user_chunks += 1
                current_offset += 1

            current_offset = _append_extraction_batches(
                steps,
                session_num=session_num,
                user_chunks=session_user_chunks,
                current_offset=current_offset,
            )

        raw_question = record.get("question")
        if not isinstance(raw_question, str) or not raw_question.strip():
            raise ValueError(f"LongMemEval record {raw_qid!r} missing non-empty 'question'")
        question = raw_question.strip()
        all_texts.append(question)

        if question_dt is not None:
            q_offset = max(0, int((question_dt - base_dt).total_seconds()))
            current_offset = max(current_offset, q_offset)
        else:
            current_offset += 60

        is_abstention = (
            raw_qid.lower().endswith("_abs")
            or "abstention" in qtype_lower
            or qtype_lower.endswith("_abs")
            or qtype_lower.endswith("-abs")
        )
        is_fact_update = qtype_lower in ("knowledge-update", "knowledge_update")
        is_assistant_only = qtype_lower in ("single-session-assistant", "single_session_assistant")

        if is_abstention:
            expect: dict[str, Any] = {
                "abstention_probe": True,
                "expect_abstained": True,
            }
            check_abstention = True
        else:
            expect = {}
            answer_term = _normalize_answer_term(record.get("answer"))
            if answer_term is not None:
                expect["must_contain_terms"] = [answer_term]
            if is_fact_update:
                expect["fact_update_probe"] = True
            check_abstention = False

        steps.append(
            {
                "step_id": "qa_recall",
                "offset_s": current_offset,
                "op": "recall",
                "ctx": dm_ctx,
                "query": question,
                "check_abstention": check_abstention,
                "expect": expect,
            }
        )

        metadata: dict[str, Any] = {
            "total_sessions": len(sessions),
        }
        if is_assistant_only:
            metadata["assistant_source_only"] = True
        if is_abstention:
            metadata["abstention_variant"] = True

        cases.append(
            {
                "schema_version": 1,
                "case_id": case_id,
                "suite": "longmemeval",
                "category": category,
                "language": _detect_language(all_texts),
                "base_at": _format_utc_iso(base_dt),
                "steps": steps,
                "metadata": metadata,
            }
        )

    return cases


def convert_locomo_file(input_path: str | Path, output_path: str | Path) -> int:
    """Convert a local LoCoMo JSON/JSONL file into canonical LociMem eval JSONL."""
    records = _load_records_file(Path(input_path))
    cases = convert_locomo_records(records)
    return _write_cases_jsonl(cases, Path(output_path))


def convert_longmemeval_file(input_path: str | Path, output_path: str | Path) -> int:
    """Convert a local LongMemEval JSON/JSONL file into canonical LociMem eval JSONL."""
    records = _load_records_file(Path(input_path))
    cases = convert_longmemeval_records(records)
    return _write_cases_jsonl(cases, Path(output_path))


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for zero-network LoCoMo and LongMemEval dataset conversion."""
    parser = argparse.ArgumentParser(
        prog="python -m eval.adapters",
        description="Convert local LoCoMo or LongMemEval benchmark files into LociMem eval JSONL.",
    )
    parser.add_argument(
        "benchmark",
        choices=("locomo", "longmemeval"),
        help="Source benchmark format to convert.",
    )
    parser.add_argument(
        "--input",
        required=True,
        dest="input_path",
        help="Path to local input JSON or JSONL file.",
    )
    parser.add_argument(
        "--output",
        required=True,
        dest="output_path",
        help="Path to write canonical schema_version=1 JSONL output.",
    )
    args = parser.parse_args(argv)

    if args.benchmark == "locomo":
        count = convert_locomo_file(args.input_path, args.output_path)
    else:
        count = convert_longmemeval_file(args.input_path, args.output_path)

    print(f"Converted {count} {args.benchmark} case(s) to {args.output_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
