# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Shared deterministic fakes and real-SQLite engine factories for LociMemEngine tests."""

from __future__ import annotations

import hashlib
import inspect
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from locimem import (
    EmbeddingResponse,
    EngineConfig,
    IMAccessContext,
    LociMemEngine,
    StructuredLLMResponse,
    TokenUsage,
    TrustTier,
)
from locimem.engine import CostEntry, EngineObserver, RecallTrace
from locimem.models import SearchRequest, SearchResponse
from locimem.policy import ScopePolicy
from locimem.protocols import Clock, EmbeddingClient, LLMClient, SearchIndex, TokenCounter
from locimem.storage import SQLiteMemoryStore

T0 = datetime(2026, 12, 21, 7, 0, 0, tzinfo=UTC)


def deterministic_unit_vec(text: str, dim: int = 8) -> bytes:
    """Return a deterministic L2-normalized little-endian float32 vector for text."""
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    values = np.frombuffer(digest[: dim * 4], dtype="<u4").astype(np.float64)
    centered = (values % 1000) - 500.0
    norm = float(np.linalg.norm(centered))
    if norm == 0.0:
        centered[0] = 1.0
        norm = 1.0
    return (centered / norm).astype("<f4").tobytes()


def unit_vec(values: Sequence[float]) -> bytes:
    """Return an L2-normalized little-endian float32 vector."""
    arr = np.asarray(values, dtype="<f4")
    norm = float(np.linalg.norm(arr.astype(np.float64)))
    return (arr / norm).astype("<f4").tobytes()


class FakeClock:
    """Controllable UTC clock implementing locimem.Clock."""

    def __init__(self, start: datetime = T0) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, *, seconds: float = 0.0, days: float = 0.0) -> datetime:
        self._now = self._now + timedelta(seconds=seconds, days=days)
        return self._now


class FaultyTokenCounter:
    """Configurable TokenCounter that violates contract or raises for fallback testing."""

    def __init__(self, fn: Callable[[str], Any]) -> None:
        self._fn = fn
        self.calls: list[str] = []

    def count(self, text: str) -> int:
        self.calls.append(text)
        return self._fn(text)  # type: ignore[no-any-return]


class FakeEmbeddingClient:
    """Deterministic programmable EmbeddingClient for black-box engine tests."""

    def __init__(
        self,
        *,
        model_id: str = "fake-embed-v1",
        embedding_fingerprint: str = "fake-embed-v1:8",
        dim: int = 8,
        usage: TokenUsage | None = None,
        vector_fn: Callable[[str], bytes] | None = None,
        on_call: Callable[[Sequence[str]], Awaitable[None]] | None = None,
    ) -> None:
        self.model_id = model_id
        self.embedding_fingerprint = embedding_fingerprint
        self.dim = dim
        self.usage = usage
        self._outcomes: deque[EmbeddingResponse | BaseException] = deque()
        self._vector_fn = vector_fn
        self._on_call = on_call
        self.calls: list[list[str]] = []

    def push(self, outcome: EmbeddingResponse | BaseException) -> None:
        self._outcomes.append(outcome)

    async def embed(self, texts: Sequence[str]) -> EmbeddingResponse:
        batch = list(texts)
        self.calls.append(batch)
        if self._on_call is not None:
            await self._on_call(batch)
        if self._outcomes:
            nxt = self._outcomes.popleft()
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt
        vectors = [
            (
                self._vector_fn(t)
                if self._vector_fn is not None
                else deterministic_unit_vec(t, self.dim)
            )
            for t in batch
        ]
        return EmbeddingResponse(
            model_id=self.model_id,
            vectors=vectors,
            embedding_fingerprint=self.embedding_fingerprint,
            usage=self.usage,
        )


class FakeLLMClient:
    """Deterministic programmable LLMClient for extraction testing."""

    def __init__(
        self,
        *,
        model_id: str = "fake-llm-v1",
        usage: TokenUsage | None = None,
        outcomes: Sequence[
            dict[str, Any]
            | BaseException
            | Callable[
                [Sequence[Mapping[str, Any]], Mapping[str, Any]],
                dict[str, Any] | Awaitable[dict[str, Any]],
            ]
        ] = (),
    ) -> None:
        self.model_id = model_id
        self.usage = usage
        self._outcomes: deque[Any] = deque(outcomes)
        self.calls: list[tuple[list[dict[str, Any]], dict[str, Any]]] = []

    def push(self, outcome: Any) -> None:
        self._outcomes.append(outcome)

    async def generate_structured(
        self,
        messages: Sequence[Mapping[str, Any]],
        output_schema: Mapping[str, Any],
    ) -> StructuredLLMResponse:
        copied_msgs = [dict(m) for m in messages]
        copied_schema = dict(output_schema)
        self.calls.append((copied_msgs, copied_schema))
        data: dict[str, Any] = {"operations": []}
        if self._outcomes:
            nxt = self._outcomes.popleft()
            if isinstance(nxt, BaseException):
                raise nxt
            if callable(nxt):
                result: Any = nxt(copied_msgs, copied_schema)
                data = await result if inspect.isawaitable(result) else result
            else:
                data = nxt
        return StructuredLLMResponse(model_id=self.model_id, data=data, usage=self.usage)


class RecordingObserver:
    """In-memory EngineObserver recorder with optional exception injection."""

    def __init__(
        self,
        *,
        raise_on_recall: BaseException | None = None,
        raise_on_cost: BaseException | None = None,
    ) -> None:
        self.traces: list[RecallTrace] = []
        self.costs: list[CostEntry] = []
        self.raise_on_recall = raise_on_recall
        self.raise_on_cost = raise_on_cost

    def on_recall(self, trace: RecallTrace) -> None:
        self.traces.append(trace)
        if self.raise_on_recall is not None:
            raise self.raise_on_recall

    def on_cost(self, entry: CostEntry) -> None:
        self.costs.append(entry)
        if self.raise_on_cost is not None:
            raise self.raise_on_cost


class FaultySearchIndex:
    """SearchIndex wrapper that raises queued errors before delegating to SQLiteMemoryStore."""

    def __init__(self) -> None:
        self._inner: SearchIndex | None = None
        self._errors: deque[BaseException] = deque()

    def bind(self, inner: SearchIndex) -> FaultySearchIndex:
        self._inner = inner
        return self

    def fail_next(self, error: BaseException) -> None:
        self._errors.append(error)

    async def search(self, request: SearchRequest) -> SearchResponse:
        if self._errors:
            raise self._errors.popleft()
        assert self._inner is not None
        return await self._inner.search(request)


def group_ctx(
    *,
    tenant_id: str = "t1",
    platform: str = "im",
    persona_id: str | None = "p1",
    group_id: str = "100",
    sender_id: str = "u_alice",
    tier: TrustTier = TrustTier.member,
) -> IMAccessContext:
    return IMAccessContext(
        tenant_id=tenant_id,
        channel_kind="group",
        platform=platform,
        persona_id=persona_id,
        group_id=group_id,
        sender_id=sender_id,
        sender_trust_tier=tier,
    )


def dm_ctx(
    *,
    tenant_id: str = "t1",
    platform: str = "im",
    persona_id: str | None = "p1",
    sender_id: str = "u_alice",
    tier: TrustTier = TrustTier.member,
) -> IMAccessContext:
    return IMAccessContext(
        tenant_id=tenant_id,
        channel_kind="dm",
        platform=platform,
        persona_id=persona_id,
        group_id=None,
        sender_id=sender_id,
        sender_trust_tier=tier,
    )


def system_ctx(
    *,
    tenant_id: str = "t1",
    sender_id: str = "sys_ops",
    persona_id: str | None = None,
) -> IMAccessContext:
    return IMAccessContext(
        tenant_id=tenant_id,
        channel_kind="system",
        platform=None,
        persona_id=persona_id,
        group_id=None,
        sender_id=sender_id,
        sender_trust_tier=TrustTier.system,
    )


@asynccontextmanager
async def open_engine(
    tmp_path: Path,
    *,
    db_name: str = "engine.db",
    search_index: SearchIndex | None = None,
    policy: ScopePolicy[IMAccessContext] | None = None,
    llm_client: LLMClient | None = None,
    embedding_client: EmbeddingClient | None = None,
    token_counter: TokenCounter | None = None,
    clock: Clock | None = None,
    observer: EngineObserver | None = None,
    config: EngineConfig | None = None,
) -> AsyncIterator[tuple[LociMemEngine, SQLiteMemoryStore]]:
    """Open a real temporary SQLiteMemoryStore and LociMemEngine, always closing on exit."""
    async with SQLiteMemoryStore(tmp_path / db_name) as store:
        if isinstance(search_index, FaultySearchIndex):
            search_index.bind(store)
        engine = LociMemEngine(
            store=store,
            search_index=search_index,
            policy=policy,
            llm_client=llm_client,
            embedding_client=embedding_client,
            token_counter=token_counter,
            clock=clock,
            observer=observer,
            config=config,
        )
        yield engine, store
