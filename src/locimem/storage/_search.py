# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Hybrid search scoring, decay, chunked vector dot-product, and lazy hit ranking."""

from __future__ import annotations

import math
import time
import unicodedata
from collections.abc import Sequence
from typing import Any

import numpy as np

from locimem.errors import StorageError, ValidationError
from locimem.identifiers import (
    MAX_SUMMARY_BYTES,
    MAX_TITLE_BYTES,
    format_artifact_ref,
    format_source_ref,
)
from locimem.models import (
    ArtifactKind,
    DecayPolicy,
    SearchHit,
    TrustTier,
)
from locimem.storage._schema import INT_TO_TRUST_TIER, us_to_datetime

# Empirically calibrated retrieval constants (see ADR 0001).
TITLE_BM25_WEIGHT: float = 2.0
SUMMARY_BM25_WEIGHT: float = 1.0
_LEXICAL_WEIGHT: float = 0.45
_VECTOR_WEIGHT: float = 0.55
_BM25_NORM_SCALE: float = 2.0
_EPISODIC_HALF_LIFE_DAYS: float = 365.0
_RAW_SOURCE_FALLBACK_WEIGHT: float = 0.6
_VECTOR_MIN_COSINE: float = 0.35

_US_PER_DAY: float = 86_400_000_000.0
_VECTOR_BATCH_SIZE: int = 2048


def compute_cosine_scores(
    vector_blobs: Sequence[bytes],
    query_vec_bytes: bytes,
    dim: int,
) -> list[float]:
    """Compute exact float32 cosine dot products in chunks off the asyncio event loop.

    Fails closed with ``StorageError(retryable=False)`` on corrupted length,
    non-finite stored values, or non-finite dot products.
    """
    if not vector_blobs:
        return []

    expected_bytes = dim * 4
    query_vec = np.frombuffer(query_vec_bytes, dtype="<f4")

    scores: list[float] = []
    for start in range(0, len(vector_blobs), _VECTOR_BATCH_SIZE):
        chunk = vector_blobs[start : start + _VECTOR_BATCH_SIZE]
        for blob in chunk:
            if len(blob) != expected_bytes:
                raise StorageError(
                    "Corrupted embedding vector byte length in storage",
                    retryable=False,
                    reason="corrupted_embedding_vector",
                )

        matrix = np.frombuffer(b"".join(chunk), dtype="<f4").reshape(len(chunk), dim)
        if not np.all(np.isfinite(matrix)):
            raise StorageError(
                "Corrupted non-finite embedding vector in storage",
                retryable=False,
                reason="corrupted_embedding_vector",
            )

        with np.errstate(over="ignore", invalid="ignore", under="ignore"):
            dots = matrix @ query_vec

        if not np.all(np.isfinite(dots)):
            raise StorageError(
                "Corrupted non-finite dot product from stored embedding vector",
                retryable=False,
                reason="corrupted_embedding_dot_product",
            )

        scores.extend(np.clip(dots, -1.0, 1.0).tolist())

    return scores


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    cut = max_bytes
    while cut > 0 and (encoded[cut] & 0xC0) == 0x80:
        cut -= 1
    return encoded[:cut].decode("utf-8")


def _sanitize_source_text(content: str) -> tuple[str, str] | None:
    """Sanitize raw source content into valid ``(title, summary)`` or None if empty."""
    # Normalize all line breaks to LF and strip non-LF Cc/Cf/Zl/Zp in a single pass.
    normalized = (
        content.replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\u2028", "\n")
        .replace("\u2029", "\n")
    )
    summary_clean = "".join(
        ch
        for ch in normalized
        if ch == "\n" or unicodedata.category(ch) not in ("Cc", "Cf", "Zl", "Zp")
    )
    summary = _truncate_utf8(summary_clean, MAX_SUMMARY_BYTES)
    title = _truncate_utf8(summary_clean.replace("\n", " ").strip(), MAX_TITLE_BYTES).strip()

    if not title or not summary.strip():
        return None
    return (title, summary)


def _normalize_bm25(raw_bm25: float) -> float:
    if not math.isfinite(raw_bm25):
        return 0.0
    pos = max(0.0, -raw_bm25)
    return pos / (pos + _BM25_NORM_SCALE)


def _compute_decay(
    *,
    decay_policy: DecayPolicy,
    now_us: int,
    last_accessed_at_us: int | None,
    created_at_us: int,
    strength: float,
) -> float:
    if not math.isfinite(strength) or strength <= 0.0:
        raise StorageError(
            f"Corrupted artifact strength in storage: {strength!r}",
            retryable=False,
            reason="corrupted_artifact_strength",
        )
    if decay_policy == DecayPolicy.none:
        return 1.0
    ref_us = last_accessed_at_us if last_accessed_at_us is not None else created_at_us
    age_days = max(0.0, (now_us - ref_us) / _US_PER_DAY)
    exponent = (age_days / _EPISODIC_HALF_LIFE_DAYS) / strength
    return float(0.5**exponent)


def _decode_trusted_tier(raw_tier: int) -> TrustTier:
    tier = INT_TO_TRUST_TIER.get(raw_tier)
    if tier is None or tier == TrustTier.untrusted:
        raise StorageError(
            f"Corrupted trust_tier in storage: {raw_tier!r}",
            retryable=False,
            reason="corrupted_trust_tier",
        )
    return tier


def rank_search_snapshot(
    *,
    lexical_rows: Sequence[Sequence[Any]],
    vector_rows: Sequence[Sequence[Any]],
    source_rows: Sequence[Sequence[Any]],
    lineage_rows: Sequence[Sequence[Any]],
    query_vec_bytes: bytes | None,
    query_dim: int,
    now_us: int,
    limit: int,
    max_per_sender: int | None,
) -> tuple[list[SearchHit], int, int, float, float]:
    """Run vector cosine, scoring, decay, capping, and lazy SearchHit hydration off-loop."""
    artifact_rows: dict[str, Sequence[Any]] = {}
    artifact_lex_bm25: dict[str, float] = {}
    for r in lexical_rows:
        aid = str(r[0])
        artifact_rows[aid] = r
        artifact_lex_bm25[aid] = float(r[12])

    vector_aids: list[str] = []
    vector_blobs: list[bytes] = []
    for r in vector_rows:
        aid = str(r[0])
        if aid not in artifact_rows:
            artifact_rows[aid] = r
        vector_aids.append(aid)
        vector_blobs.append(bytes(r[12]))

    t_vec_start = time.perf_counter()
    artifact_vec_cos: dict[str, float] = {}
    if vector_blobs and query_vec_bytes is not None:
        scores = compute_cosine_scores(vector_blobs, query_vec_bytes, query_dim)
        for aid, cos_score in zip(vector_aids, scores, strict=True):
            artifact_vec_cos[aid] = cos_score
    vector_ms = max(0.0, (time.perf_counter() - t_vec_start) * 1000.0)

    t_rank_start = time.perf_counter()
    senders_acc: dict[str, set[str]] = {}
    for hr in lineage_rows:
        senders_acc.setdefault(str(hr[0]), set()).add(str(hr[1]))
    artifact_senders = {aid: tuple(sorted(s)) for aid, s in senders_acc.items()}

    # Lightweight candidate tuples:
    # (-score, ref, is_artifact, raw_row, score, lex_score, vec_score, decay, tier, senders)
    light_candidates: list[
        tuple[
            float, str, bool, Sequence[Any], float, float, float, float, TrustTier, tuple[str, ...]
        ]
    ] = []

    for artifact_id, row in artifact_rows.items():
        raw_bm25 = artifact_lex_bm25.get(artifact_id)
        vec_cos = artifact_vec_cos.get(artifact_id)

        # Skip pure-vector candidates that did not cross minimum cosine threshold.
        if raw_bm25 is None and (vec_cos is None or vec_cos <= _VECTOR_MIN_COSINE):
            continue

        lex_score = _normalize_bm25(raw_bm25) if raw_bm25 is not None else 0.0
        vec_score = max(0.0, vec_cos) if vec_cos is not None else 0.0

        senders = artifact_senders.get(artifact_id)
        if not senders:
            raise StorageError(
                f"Artifact {artifact_id} has no artifact_lineage rows",
                retryable=False,
                reason="missing_artifact_lineage",
            )

        tier = _decode_trusted_tier(int(row[10]))
        try:
            decay_policy = DecayPolicy(str(row[9]))
            ref = format_artifact_ref(str(row[2]), artifact_id)
        except (ValidationError, ValueError):
            raise StorageError(
                f"Corrupted persisted artifact row {artifact_id!r}",
                retryable=False,
                reason="corrupted_row",
            ) from None

        decay_factor = _compute_decay(
            decay_policy=decay_policy,
            now_us=now_us,
            last_accessed_at_us=None if row[8] is None else int(row[8]),
            created_at_us=int(row[11]),
            strength=float(row[7]),
        )
        score = (_LEXICAL_WEIGHT * lex_score + _VECTOR_WEIGHT * vec_score) * decay_factor
        light_candidates.append(
            (-score, ref, True, row, score, lex_score, vec_score, decay_factor, tier, senders)
        )

    # Deduplicate source candidates by source_id (defensive; source_id is PK).
    seen_source_ids: set[str] = set()
    for srow in source_rows:
        source_id = str(srow[0])
        if source_id in seen_source_ids:
            continue
        seen_source_ids.add(source_id)

        tier = _decode_trusted_tier(int(srow[3]))
        if tier == TrustTier.system:
            raise StorageError(
                f"Corrupted system trust_tier on source {source_id}",
                retryable=False,
                reason="corrupted_trust_tier",
            )

        try:
            ref = format_source_ref(source_id)
        except (ValidationError, ValueError):
            raise StorageError(
                f"Corrupted persisted source row {source_id!r}",
                retryable=False,
                reason="corrupted_row",
            ) from None

        raw_lex = _normalize_bm25(float(srow[6]))
        score = _LEXICAL_WEIGHT * raw_lex * _RAW_SOURCE_FALLBACK_WEIGHT
        light_candidates.append(
            (-score, ref, False, srow, score, raw_lex, 0.0, 0.0, tier, (str(srow[2]),))
        )

    # Deterministic global sort by (-score, ref ASC; str order == UTF-8 byte order).
    light_candidates.sort(key=lambda item: (item[0], item[1]))

    # Apply member-only max_per_sender cap and lazy SearchHit hydration before truncating at limit.
    hits: list[SearchHit] = []
    capped_hits = 0
    skipped_empty_sources = 0
    sender_counts: dict[str, int] = {}

    for (
        _,
        ref,
        is_artifact,
        row,
        score,
        lex_score,
        vec_score,
        decay_factor,
        tier,
        senders,
    ) in light_candidates:
        if len(hits) >= limit:
            break

        src_title = ""
        src_summary = ""
        if not is_artifact:
            sanitized = _sanitize_source_text(str(row[4]))
            if sanitized is None:
                skipped_empty_sources += 1
                continue
            src_title, src_summary = sanitized

        if max_per_sender is not None and tier == TrustTier.member:
            if any(sender_counts.get(sid, 0) >= max_per_sender for sid in senders):
                capped_hits += 1
                continue
            for sid in senders:
                sender_counts[sid] = sender_counts.get(sid, 0) + 1

        if is_artifact:
            try:
                hits.append(
                    SearchHit(
                        record_type="artifact",
                        ref=ref,
                        scope_id=str(row[1]),
                        family=str(row[2]),
                        artifact_kind=ArtifactKind(str(row[3])),
                        origin_sender_ids=senders,
                        trust_tier=tier,  # type: ignore[arg-type]
                        title=str(row[4]),
                        summary=str(row[5]),
                        score=score,
                        score_breakdown={
                            "lexical": lex_score,
                            "vector": vec_score,
                            "decay": decay_factor,
                        },
                        valid_from=us_to_datetime(int(row[6])),
                        created_at=us_to_datetime(int(row[11])),
                    )
                )
            except (ValidationError, ValueError):
                raise StorageError(
                    f"Corrupted persisted artifact row {str(row[0])!r}",
                    retryable=False,
                    reason="corrupted_row",
                ) from None
        else:
            try:
                hits.append(
                    SearchHit(
                        record_type="source",
                        ref=ref,
                        scope_id=str(row[1]),
                        family=None,
                        artifact_kind=None,
                        origin_sender_ids=senders,
                        trust_tier=tier,  # type: ignore[arg-type]
                        title=src_title,
                        summary=src_summary,
                        score=score,
                        score_breakdown={
                            "lexical": lex_score,
                            "raw_fallback_weight": _RAW_SOURCE_FALLBACK_WEIGHT,
                        },
                        valid_from=None,
                        created_at=us_to_datetime(int(row[5])),
                    )
                )
            except (ValidationError, ValueError):
                raise StorageError(
                    f"Corrupted persisted source row {str(row[0])!r}",
                    retryable=False,
                    reason="corrupted_row",
                ) from None

    total_candidates = len(light_candidates) - skipped_empty_sources
    rank_ms = max(0.0, (time.perf_counter() - t_rank_start) * 1000.0)
    return (hits, total_candidates, capped_hits, vector_ms, rank_ms)
