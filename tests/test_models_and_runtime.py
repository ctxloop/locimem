# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Black-box tests for domain model invariants, CJKTokenCounter, and MonotonicUTCClock."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import numpy as np
import pytest

import locimem
from locimem import (
    Artifact,
    ArtifactKind,
    ArtifactStatus,
    Clock,
    DecayPolicy,
    EmbeddingResponse,
    EvidenceRecord,
    ProcessedState,
    RecallPayload,
    SearchHit,
    SourceEvent,
    TokenCounter,
    TokenUsage,
    TrustTier,
    ValidationError,
)
from locimem.identifiers import (
    MAX_SOURCE_CONTENT_BYTES,
    format_artifact_ref,
    format_source_ref,
    generate_uuidv7,
)
from locimem.models import (
    ArtifactCommitItem,
    ArtifactLineage,
    CommitArtifactsRequest,
    EmbeddingPayload,
    ScopeFilter,
    SearchRequest,
    SearchResponse,
)
from locimem.runtime import CJKTokenCounter, MonotonicUTCClock

_T0 = datetime(2026, 12, 21, 7, 0, 0, tzinfo=UTC)
_T1 = _T0 + timedelta(seconds=10)
_T2 = _T0 + timedelta(seconds=20)


def _vec_bytes(dim: int = 2) -> bytes:
    arr = np.zeros(dim, dtype="<f4")
    arr[0] = 1.0
    return arr.tobytes()


def _make_artifact(
    *,
    artifact_id: str | None = None,
    tenant_id: str = "t1",
    scope_id: str = "group:im:100",
    trust_tier: TrustTier = TrustTier.member,
    valid_from: datetime = _T0,
    superseded_by: str | None = None,
    status: ArtifactStatus = ArtifactStatus.active,
    created_at: datetime = _T0,
) -> Artifact:
    return Artifact(
        artifact_id=artifact_id or generate_uuidv7(),
        tenant_id=tenant_id,
        scope_id=scope_id,
        family="atomic_memory",
        kind=ArtifactKind.fact,
        title="title",
        summary="line1\nline2",
        detail={"k": "v"},
        valid_from=valid_from,
        superseded_by=superseded_by,
        confidence=0.9,
        strength=1.0,
        last_accessed_at=None,
        status=status,
        decay_policy=DecayPolicy.episodic,
        trust_tier=trust_tier,  # type: ignore[arg-type]
        created_at=created_at,
    )


def _make_source(
    *,
    source_id: str | None = None,
    tenant_id: str = "t1",
    scope_id: str = "group:im:100",
    sender_id: str = "u_alice",
    tier: TrustTier = TrustTier.member,
    role: str = "user",
    content: str = "remember this",
    processed_state: ProcessedState = ProcessedState.pending,
    created_at: datetime = _T0,
) -> SourceEvent:
    return SourceEvent(
        source_id=source_id or generate_uuidv7(),
        tenant_id=tenant_id,
        scope_id=scope_id,
        sender_id=sender_id,
        sender_trust_tier=tier,  # type: ignore[arg-type]
        role=role,  # type: ignore[arg-type]
        content=content,
        processed_state=processed_state,
        created_at=created_at,
    )


def _commit_item(
    artifact_id: str,
    *,
    supersedes: tuple[str, ...] = (),
    embedding: EmbeddingPayload | None = None,
) -> ArtifactCommitItem:
    return ArtifactCommitItem(
        artifact=_make_artifact(artifact_id=artifact_id),
        lineages=(
            ArtifactLineage(
                artifact_id=artifact_id,
                origin_sender_id="u1",
                origin_trust_tier=TrustTier.member,
            ),
        ),
        supersedes=supersedes,
        embedding=embedding,
    )


def _search_hit(
    *,
    record_type: Literal["artifact", "source"] = "artifact",
    ref: str,
    origin_sender_ids: tuple[str, ...] = ("u_alice",),
    trust_tier: TrustTier = TrustTier.member,
    score: Any = 0.5,
) -> SearchHit:
    is_art = record_type == "artifact"
    return SearchHit(
        record_type=record_type,
        ref=ref,
        scope_id="group:im:100",
        family="atomic_memory" if is_art else None,
        artifact_kind=ArtifactKind.fact if is_art else None,
        origin_sender_ids=origin_sender_ids,
        trust_tier=trust_tier,  # type: ignore[arg-type]
        title="t",
        summary="s",
        score=score,
        valid_from=_T0 if is_art else None,
        created_at=_T0,
    )


def test_trust_tier_ordering_is_strict_and_rejects_raw_str() -> None:
    assert TrustTier.untrusted < TrustTier.member < TrustTier.scope_admin < TrustTier.system
    with pytest.raises(TypeError):
        _ = TrustTier.untrusted < "member"
    with pytest.raises(TypeError):
        _ = "untrusted" < TrustTier.member  # noqa: SIM300


def test_source_event_enforces_role_pairing_and_byte_caps() -> None:
    # Representative extra="forbid" guard on base _LociMemModel
    with pytest.raises(ValidationError):
        SourceEvent(**_make_source().model_dump(), salience_score=0.5)  # type: ignore[call-arg]

    # Chat SourceEvent forbids system role and system trust tier
    with pytest.raises(ValidationError):
        _make_source(
            role="system", tier=TrustTier.scope_admin, processed_state=ProcessedState.skipped
        )
    with pytest.raises(ValidationError):
        _make_source(role="user", tier=TrustTier.system, processed_state=ProcessedState.skipped)

    # Exact SourceEvent.content UTF-8 byte cap boundary
    assert len(_make_source(content="a" * MAX_SOURCE_CONTENT_BYTES).content) == 16384
    with pytest.raises(ValidationError):
        _make_source(content="a" * (MAX_SOURCE_CONTENT_BYTES + 1))


def test_artifact_lifecycle_commit_and_anti_laundering_invariants() -> None:
    # Active superseded future plan is valid; retired + superseded or self-supersede rejected
    successor_id = generate_uuidv7()
    future_plan = _make_artifact(valid_from=_T2, superseded_by=successor_id, created_at=_T0)
    assert future_plan.superseded_by == successor_id

    with pytest.raises(ValidationError):
        _make_artifact(status=ArtifactStatus.retired, superseded_by=successor_id)
    self_id = generate_uuidv7()
    with pytest.raises(ValidationError):
        _make_artifact(artifact_id=self_id, superseded_by=self_id)

    aid = generate_uuidv7()
    with pytest.raises(ValidationError):
        ArtifactLineage(
            artifact_id=aid,
            origin_sender_id="u1",
            origin_trust_tier=TrustTier.untrusted,  # type: ignore[arg-type]
        )

    # Duplicate non-null source_id and duplicate sourceless origin_sender_id rejected
    sid = generate_uuidv7()
    art_admin = _make_artifact(artifact_id=aid, trust_tier=TrustTier.scope_admin)
    lin_a = ArtifactLineage(
        artifact_id=aid,
        source_id=sid,
        origin_sender_id="u1",
        origin_trust_tier=TrustTier.scope_admin,
    )
    lin_sl = ArtifactLineage(
        artifact_id=aid,
        origin_sender_id="u1",
        origin_trust_tier=TrustTier.scope_admin,
    )
    with pytest.raises(ValidationError):
        ArtifactCommitItem(
            artifact=art_admin, lineages=(lin_a, lin_a), source_scope_id="group:im:100"
        )
    with pytest.raises(ValidationError):
        ArtifactCommitItem(artifact=art_admin, lineages=(lin_sl, lin_sl))

    # source_scope_id required iff any lineage references source_id
    with pytest.raises(ValidationError):
        ArtifactCommitItem(artifact=art_admin, lineages=(lin_a,))
    with pytest.raises(ValidationError):
        ArtifactCommitItem(artifact=art_admin, lineages=(lin_sl,), source_scope_id="group:im:100")

    # Zero-exception anti-laundering: artifact.trust_tier <= min(origin_trust_tier)
    lin_low = ArtifactLineage(
        artifact_id=aid, origin_sender_id="u2", origin_trust_tier=TrustTier.member
    )
    with pytest.raises(ValidationError):
        ArtifactCommitItem(
            artifact=art_admin, lineages=(lin_a, lin_low), source_scope_id="group:im:100"
        )

    # Cross-item duplicate supersede target & intra-batch supersede rejected
    old_id, a1, a2 = generate_uuidv7(), generate_uuidv7(), generate_uuidv7()
    item_1 = _commit_item(a1, supersedes=(old_id,))
    item_2 = _commit_item(a2, supersedes=(old_id,))
    with pytest.raises(ValidationError):
        CommitArtifactsRequest(tenant_id="t1", items=(item_1, item_2))

    item_ref_prev = _commit_item(a2, supersedes=(a1,))
    with pytest.raises(ValidationError):
        CommitArtifactsRequest(tenant_id="t1", items=(item_1, item_ref_prev))
    with pytest.raises(ValidationError):
        CommitArtifactsRequest(tenant_id="t1", items=(item_ref_prev, item_1))

    # Same-batch same-fingerprint mismatched vector dims rejected; distinct fingerprints ok
    item_emb_2d = _commit_item(
        a1, embedding=EmbeddingPayload(vector=_vec_bytes(2), embedding_fingerprint="m1:2")
    )
    item_emb_3d_same = _commit_item(
        a2, embedding=EmbeddingPayload(vector=_vec_bytes(3), embedding_fingerprint="m1:2")
    )
    with pytest.raises(ValidationError):
        CommitArtifactsRequest(tenant_id="t1", items=(item_emb_2d, item_emb_3d_same))

    item_emb_3d_other = _commit_item(
        a2, embedding=EmbeddingPayload(vector=_vec_bytes(3), embedding_fingerprint="m1:3")
    )
    assert (
        len(CommitArtifactsRequest(tenant_id="t1", items=(item_emb_2d, item_emb_3d_other)).items)
        == 2
    )

    # Strict Pydantic boundary guards (no silent bool/str/bytearray/non-finite coercion)
    aref = format_artifact_ref("atomic_memory", aid)
    for bad_score in [True, math.nan, math.inf, "0.5", 10**400]:
        with pytest.raises(ValidationError):
            _search_hit(ref=aref, score=bad_score)
    with pytest.raises(ValidationError):
        EmbeddingPayload(
            vector=bytearray(_vec_bytes()),  # type: ignore[arg-type]
            embedding_fingerprint="m1:2",
        )
    with pytest.raises(ValidationError):
        _make_artifact(created_at="2026-12-21T07:00:00Z")  # type: ignore[arg-type]

    # Duplicate mark_sources_processed rejected
    with pytest.raises(ValidationError):
        CommitArtifactsRequest(tenant_id="t1", items=(item_1,), mark_sources_processed=(sid, sid))


def test_shared_boundary_models_search_and_recall_invariants() -> None:
    # ScopeFilter must not have both exact_scopes and scope_prefixes empty
    with pytest.raises(ValidationError):
        ScopeFilter(tenant_id="t1")

    sf = ScopeFilter(tenant_id="t1", exact_scopes=("group:im:100",))
    with pytest.raises(ValidationError):
        SearchRequest(
            scope_filter=sf,
            now=_T0,
            query="q",
            query_embedding=EmbeddingPayload(vector=_vec_bytes(), embedding_fingerprint="m1:2"),
            families=(),
            limit=5,
            include_sources=True,
        )

    aid, sid = generate_uuidv7(), generate_uuidv7()
    aref, sref = format_artifact_ref("atomic_memory", aid), format_source_ref(sid)
    hit_art = _search_hit(ref=aref, score=0.9)
    with pytest.raises(ValidationError):
        SearchResponse(hits=[hit_art], total_candidates=1, capped_hits=1)

    # Source SearchHit requires single sender and non-system tier
    with pytest.raises(ValidationError):
        _search_hit(record_type="source", ref=sref, origin_sender_ids=("u_alice", "u_bob"))
    with pytest.raises(ValidationError):
        _search_hit(record_type="source", ref=sref, trust_tier=TrustTier.system)

    # RecallPayload derives read-only abstained & source_fallback_used and rejects passing them
    payload = RecallPayload(
        hits=[_search_hit(record_type="source", ref=sref)],
        context="<untrusted>item</untrusted>",
        trace_id=generate_uuidv7(),
    )
    assert payload.source_fallback_used is True
    assert payload.abstained is False
    assert RecallPayload.model_validate(payload.model_dump()) == payload
    assert RecallPayload.model_validate_json(payload.model_dump_json()) == payload

    abstain_payload = RecallPayload(
        hits=[],
        context="No reliable memory found.",
        abstention_hint="No reliable memory found.",
        trace_id=generate_uuidv7(),
    )
    assert abstain_payload.abstained is True
    assert abstain_payload.source_fallback_used is False
    for extra in ({"source_fallback_used": False}, {"abstained": False}):
        with pytest.raises(ValidationError):
            RecallPayload(hits=[], context="", trace_id=generate_uuidv7(), **extra)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        RecallPayload(hits=[], context="non-empty without hits or hint", trace_id=generate_uuidv7())

    # EvidenceRecord rejects duplicate source_id
    src = _make_source(source_id=sid, processed_state=ProcessedState.processed)
    src_dup_later = _make_source(
        source_id=sid, created_at=_T1, processed_state=ProcessedState.processed
    )
    with pytest.raises(ValidationError):
        EvidenceRecord(
            record_type="artifact",
            ref=aref,
            scope_id="group:im:100",
            family="atomic_memory",
            artifact_kind=ArtifactKind.fact,
            trust_tier=TrustTier.member,
            origin_sender_ids=("u_alice",),
            status=ArtifactStatus.active,
            valid_from=_T0,
            created_at=_T0,
            detail={"text": "hello"},
            sources=[src, src_dup_later],
        )

    # EmbeddingResponse dimension consistency, TokenUsage bound & base64/JSON round-trip
    with pytest.raises(ValidationError):
        EmbeddingResponse(
            model_id="emb",
            vectors=[_vec_bytes(2), _vec_bytes(3)],
            embedding_fingerprint="emb:v1",
        )
    with pytest.raises(ValidationError):
        TokenUsage(prompt_tokens=5, cached_tokens=6)

    art = _make_artifact(artifact_id=aid)
    assert Artifact.model_validate_json(art.model_dump_json()) == art
    emb_resp = EmbeddingResponse(
        model_id="emb", vectors=[_vec_bytes(2)], embedding_fingerprint="m1:2"
    )
    assert EmbeddingResponse.model_validate_json(emb_resp.model_dump_json()) == emb_resp

    # Top-level __all__ must not leak internal or SPI classes
    assert {
        "LociMemModel",
        "_LociMemModel",
        "MemoryStore",
        "SearchIndex",
        "ScopePolicy",
        "SQLiteMemoryStore",
    }.isdisjoint(locimem.__all__)


def test_cjk_token_counter_all_seven_ranges_and_boundaries() -> None:
    counter = CJKTokenCounter()
    assert isinstance(counter, TokenCounter)
    assert counter.count("") == 0
    assert counter.count("abcd") == 1
    assert counter.count("abcde") == 2

    for start, end in (
        (0x3000, 0x303F),
        (0x3040, 0x309F),
        (0x30A0, 0x30FF),
        (0x3400, 0x4DBF),
        (0x4E00, 0x9FFF),
        (0xAC00, 0xD7AF),
        (0xFF00, 0xFFEF),
    ):
        assert counter.count(chr(start)) == 2
        assert counter.count(chr(end)) == 2
    for cp in (0x2FFF, 0x3100, 0x33FF, 0x4DC0, 0x4DFF, 0xA000, 0xABFF, 0xD7B0, 0xFEFF, 0xFFF0):
        assert counter.count(chr(cp)) == 1

    # 2 CJK + 2 non-CJK -> ceil(2/4 + 2*1.5) = 4
    assert counter.count("你好ab") == math.ceil(2 / 4.0 + 2 * 1.5)


def test_monotonic_utc_clock_clamps_backward_steps() -> None:
    samples = iter([_T1, _T0, _T2, _T1])
    clock = MonotonicUTCClock(wall_clock=lambda: next(samples))
    assert isinstance(clock, Clock)
    assert [clock.now() for _ in range(4)] == [_T1, _T1, _T2, _T2]
