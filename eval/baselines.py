# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Arm B (raw_source_baseline) verbatim raw-source projection and runner."""

from __future__ import annotations

import contextlib
import time
from typing import Literal

from eval._common import (
    normalize_model_id,
    sanitize_multiline_text,
    sanitize_single_line_text,
    split_utf8_chunks,
    truncate_utf8_scalar,
)
from locimem.engine import CostEntry, EngineObserver
from locimem.identifiers import (
    MAX_SUMMARY_BYTES,
    MAX_TITLE_BYTES,
    generate_uuidv7,
)
from locimem.models import (
    Artifact,
    ArtifactCommitItem,
    ArtifactKind,
    ArtifactLineage,
    ArtifactStatus,
    CommitArtifactsRequest,
    DecayPolicy,
    EmbeddingPayload,
    EmbeddingResponse,
    ProcessedState,
    SourceEvent,
    TrustTier,
)
from locimem.protocols import Clock, EmbeddingClient, MemoryStore, TokenCounter

RAW_SOURCE_CHUNK_FAMILY = "raw_source_chunk"
ARM_B_SUITES = frozenset(
    {
        "privacy_attribution",
        "fact_updates",
        "recall_abstention",
        "locomo",
        "longmemeval",
    }
)


def chunk_verbatim_source(content: str) -> list[tuple[str, str]]:
    """Split sanitized source text on UTF-8 scalar boundaries into (title, summary) pairs.

    - Sanitize multiline control and format characters.
    - Split verbatim on UTF-8 scalar boundaries into chunks <= 4096 bytes for summary.
    - Trim each chunk and skip any whitespace-only chunk.
    - Take each non-empty chunk's trimmed leading <= 256 UTF-8 bytes as single-line title.
    """
    sanitized = sanitize_multiline_text(content)
    if not sanitized.strip():
        return []

    pairs: list[tuple[str, str]] = []
    for raw_chunk in split_utf8_chunks(sanitized, MAX_SUMMARY_BYTES):
        summary = raw_chunk.strip()
        if not summary:
            continue
        single_line = sanitize_single_line_text(summary).strip()
        title = truncate_utf8_scalar(single_line, MAX_TITLE_BYTES).strip()
        if not title:
            continue
        pairs.append((title, summary))

    return pairs


async def index_raw_source_chunks(
    *,
    store: MemoryStore,
    source: SourceEvent,
    embedding_client: EmbeddingClient | None,
    token_counter: TokenCounter,
    clock: Clock,
    observer: EngineObserver | None,
) -> list[Artifact]:
    """Project one whitelisted SourceEvent into verbatim raw_source_chunk artifacts for Arm B."""
    # Identical whitelist rule: skip assistant messages and untrusted sources
    if (
        source.role != "user"
        or source.sender_trust_tier == TrustTier.untrusted
        or source.processed_state != ProcessedState.pending
    ):
        return []

    chunks = chunk_verbatim_source(source.content)
    if not chunks:
        return []

    origin_trust_tier: Literal[TrustTier.member, TrustTier.scope_admin] = source.sender_trust_tier

    embeddings: list[EmbeddingPayload] | None = None
    if embedding_client is not None:
        chunk_texts = [summary for _title, summary in chunks]
        trace_id = generate_uuidv7()
        t_start = time.perf_counter()
        try:
            response = await embedding_client.embed(chunk_texts)
            latency_ms = max(0.0, (time.perf_counter() - t_start) * 1000.0)
            validated = (
                response
                if isinstance(response, EmbeddingResponse)
                else EmbeddingResponse.model_validate(response)
            )
            usage = validated.usage
            if usage is not None:
                prompt_tokens = usage.prompt_tokens
                cached_tokens = usage.cached_tokens
                estimated = False
            else:
                prompt_tokens = sum(token_counter.count(t) for t in chunk_texts)
                cached_tokens = 0
                estimated = True

            if observer is not None:
                entry = CostEntry(
                    entry_id=generate_uuidv7(),
                    trace_id=trace_id,
                    tenant_id=source.tenant_id,
                    operation="extract",
                    provider_kind="embedding",
                    model_id=normalize_model_id(validated.model_id) or "unknown",
                    prompt_tokens=prompt_tokens,
                    cached_tokens=cached_tokens,
                    completion_tokens=0,
                    estimated=estimated,
                    latency_ms=latency_ms,
                    created_at=clock.now(),
                )
                with contextlib.suppress(Exception):
                    observer.on_cost(entry)

            if len(validated.vectors) == len(chunks):
                embeddings = [
                    EmbeddingPayload(
                        vector=vec,
                        embedding_fingerprint=validated.embedding_fingerprint,
                    )
                    for vec in validated.vectors
                ]
        except Exception:
            embeddings = None

    commit_items: list[ArtifactCommitItem] = []
    for idx, (title, summary) in enumerate(chunks):
        artifact_id = generate_uuidv7()
        artifact = Artifact(
            artifact_id=artifact_id,
            tenant_id=source.tenant_id,
            scope_id=source.scope_id,
            family=RAW_SOURCE_CHUNK_FAMILY,
            kind=ArtifactKind.fact,
            title=title,
            summary=summary,
            detail={},
            valid_from=source.created_at,
            superseded_by=None,
            confidence=1.0,
            strength=1.0,
            last_accessed_at=None,
            status=ArtifactStatus.active,
            decay_policy=DecayPolicy.none,
            trust_tier=origin_trust_tier,
            created_at=source.created_at,
        )
        lineage = ArtifactLineage(
            artifact_id=artifact_id,
            source_id=source.source_id,
            origin_sender_id=source.sender_id,
            origin_trust_tier=origin_trust_tier,
        )
        commit_items.append(
            ArtifactCommitItem(
                artifact=artifact,
                lineages=(lineage,),
                supersedes=(),
                embedding=embeddings[idx] if embeddings is not None else None,
                source_scope_id=source.scope_id,
            )
        )

    request = CommitArtifactsRequest(
        tenant_id=source.tenant_id,
        items=tuple(commit_items),
        mark_sources_processed=(source.source_id,),
    )
    return await store.commit_artifacts(request)
