# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Shared test factories for black-box SQLite storage and search test suites."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np

from locimem import (
    Artifact,
    ArtifactKind,
    ArtifactStatus,
    DecayPolicy,
    IMAccessContext,
    ProcessedState,
    SourceEvent,
    TrustTier,
)
from locimem.identifiers import generate_uuidv7
from locimem.models import (
    ArtifactCommitItem,
    ArtifactLineage,
    CommitArtifactsRequest,
    EmbeddingPayload,
)
from locimem.storage import SQLiteMemoryStore

T0 = datetime(2026, 12, 21, 7, 0, 0, tzinfo=UTC)
T1 = T0 + timedelta(seconds=10)
T2 = T0 + timedelta(seconds=20)


def unit_vec(values: list[float]) -> bytes:
    arr = np.asarray(values, dtype="<f4")
    norm = float(np.linalg.norm(arr.astype(np.float64)))
    return (arr / norm).astype("<f4").tobytes()


def make_source(
    *,
    source_id: str | None = None,
    tenant_id: str = "t1",
    scope_id: str = "group:im:100",
    sender_id: str = "u_alice",
    sender_name_snapshot: str | None = "Alice",
    tier: TrustTier = TrustTier.member,
    role: str = "user",
    content: str = "hello world",
    metadata: dict[str, Any] | None = None,
    processed_state: ProcessedState = ProcessedState.pending,
    created_at: datetime = T0,
) -> SourceEvent:
    return SourceEvent(
        source_id=source_id or generate_uuidv7(),
        tenant_id=tenant_id,
        scope_id=scope_id,
        sender_id=sender_id,
        sender_name_snapshot=sender_name_snapshot,
        sender_trust_tier=tier,  # type: ignore[arg-type]
        role=role,  # type: ignore[arg-type]
        content=content,
        metadata={"msg": 1} if metadata is None else metadata,
        processed_state=processed_state,
        created_at=created_at,
    )


def make_artifact(
    *,
    artifact_id: str | None = None,
    tenant_id: str = "t1",
    scope_id: str = "group:im:100:user:u_alice",
    family: str = "atomic_memory",
    kind: ArtifactKind = ArtifactKind.fact,
    title: str = "Alice city",
    summary: str = "Alice lives in Beijing",
    trust_tier: TrustTier = TrustTier.member,
    decay_policy: DecayPolicy = DecayPolicy.episodic,
    strength: float = 1.0,
    valid_from: datetime | None = None,
    created_at: datetime = T0,
) -> Artifact:
    return Artifact(
        artifact_id=artifact_id or generate_uuidv7(),
        tenant_id=tenant_id,
        scope_id=scope_id,
        family=family,
        kind=kind,
        title=title,
        summary=summary,
        detail={"city": summary},
        valid_from=created_at if valid_from is None else valid_from,
        superseded_by=None,
        confidence=0.9,
        strength=strength,
        last_accessed_at=None,
        status=ArtifactStatus.active,
        decay_policy=decay_policy,
        trust_tier=trust_tier,  # type: ignore[arg-type]
        created_at=created_at,
    )


def commit_item(
    artifact: Artifact,
    *,
    source_id: str | None = None,
    source_scope_id: str | None = None,
    origin_sender_id: str = "u_alice",
    origin_trust_tier: TrustTier | None = None,
    supersedes: tuple[str, ...] = (),
    embedding: EmbeddingPayload | None = None,
    extra_lineages: tuple[ArtifactLineage, ...] = (),
) -> ArtifactCommitItem:
    tier = origin_trust_tier or artifact.trust_tier
    primary = ArtifactLineage(
        artifact_id=artifact.artifact_id,
        source_id=source_id,
        origin_sender_id=origin_sender_id,
        origin_trust_tier=tier,  # type: ignore[arg-type]
    )
    return ArtifactCommitItem(
        artifact=artifact,
        lineages=(primary, *extra_lineages),
        supersedes=supersedes,
        embedding=embedding,
        source_scope_id=source_scope_id,
    )


async def commit(
    store: SQLiteMemoryStore,
    *items: ArtifactCommitItem,
    tenant_id: str = "t1",
    mark_sources_processed: tuple[str, ...] = (),
) -> list[Artifact]:
    return await store.commit_artifacts(
        CommitArtifactsRequest(
            tenant_id=tenant_id,
            items=items,
            mark_sources_processed=mark_sources_processed,
        )
    )


def group_ctx(group_id: str) -> IMAccessContext:
    return IMAccessContext(
        tenant_id="t1",
        channel_kind="group",
        platform="im",
        persona_id="p1",
        group_id=group_id,
        sender_id="u_alice",
        sender_trust_tier=TrustTier.member,
    )
