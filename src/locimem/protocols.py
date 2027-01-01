# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Coarse-grained pure-data Protocol interfaces for storage, search, and runtime."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from locimem.models import (
    Artifact,
    ArtifactState,
    CommitArtifactsRequest,
    EmbeddingResponse,
    EvidenceRecord,
    ExplicitAccessRequest,
    ScopeFilter,
    SearchRequest,
    SearchResponse,
    SourceEvent,
    StructuredLLMResponse,
    TrustTier,
    UpdateSourceStateRequest,
)

__all__ = [
    "Clock",
    "EmbeddingClient",
    "LLMClient",
    "MemoryStore",
    "SearchIndex",
    "TokenCounter",
]


@runtime_checkable
class MemoryStore(Protocol):
    """Single coarse-grained storage protocol for sources, artifacts, and admin ops."""

    async def append_source(self, source: SourceEvent) -> None: ...

    async def get_artifact(
        self,
        scope_filter: ScopeFilter,
        artifact_id: str,
    ) -> ArtifactState | None: ...

    async def count_recent_writes(
        self,
        scope_filter: ScopeFilter,
        origin_sender_id: str,
        since: datetime,
        trust_tier: TrustTier | None = None,
    ) -> int: ...

    async def commit_artifacts(self, request: CommitArtifactsRequest) -> list[Artifact]: ...

    async def get_evidence(
        self,
        scope_filter: ScopeFilter,
        ref: str,
    ) -> EvidenceRecord | None: ...

    async def record_explicit_access(self, request: ExplicitAccessRequest) -> None: ...

    async def retire_artifact(
        self,
        tenant_id: str,
        scope_id: str,
        artifact_id: str,
    ) -> Artifact: ...

    async def list_pending_sources(
        self,
        tenant_id: str,
        limit: int,
        scope_id: str | None = None,
    ) -> list[SourceEvent]: ...

    async def update_source_state(self, request: UpdateSourceStateRequest) -> None: ...

    async def restore_artifact(
        self,
        tenant_id: str,
        scope_id: str,
        artifact_id: str,
    ) -> Artifact: ...

    async def prune_unreferenced_sources(
        self,
        tenant_id: str,
        scope_id: str,
        older_than: datetime,
    ) -> int: ...

    async def purge_scopes(self, scope_filter: ScopeFilter) -> int: ...


@runtime_checkable
class SearchIndex(Protocol):
    """Coarse-grained hybrid search read facet."""

    async def search(self, request: SearchRequest) -> SearchResponse: ...


@runtime_checkable
class EmbeddingClient(Protocol):
    """Asynchronous batch embedding provider client."""

    async def embed(self, texts: Sequence[str]) -> EmbeddingResponse:
        """Embed a non-empty sequence of texts into equal-length vectors.

        Returns little-endian L2-normalized ``float32`` byte vectors with
        ``len(vectors) == len(texts)`` and a ``<= 256``-byte ``embedding_fingerprint``
        identifying model and dimension. Raises ``ProviderError`` on provider
        failure and propagates ``asyncio.CancelledError`` untouched.
        """
        ...


@runtime_checkable
class LLMClient(Protocol):
    """Asynchronous structured-output LLM provider client."""

    async def generate_structured(
        self,
        messages: Sequence[Mapping[str, Any]],
        output_schema: Mapping[str, Any],
    ) -> StructuredLLMResponse:
        """Generate strict JSON matching ``output_schema`` (JSON Schema mapping).

        ``messages`` is a sequence of chat message mappings with at least
        ``role`` (``"system"`` / ``"user"`` / ``"assistant"``) and ``content`` (``str``).
        """
        ...


@runtime_checkable
class TokenCounter(Protocol):
    """Synchronous pure-data token counter returning non-negative integers."""

    def count(self, text: str) -> int: ...


@runtime_checkable
class Clock(Protocol):
    """Synchronous clock returning timezone-aware UTC datetime."""

    def now(self) -> datetime: ...
