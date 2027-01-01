# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Observer dispatch, cost metering, embedding degradation, and rate-limit scope filters."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Sequence
from datetime import datetime

from locimem.engine._models import (
    MAX_MODEL_ID_BYTES,
    CostEntry,
    CostOperation,
    EngineObserver,
    ProviderKind,
    RecallTrace,
)
from locimem.engine._sanitization import (
    SafeTokenCounter,
    strip_control_and_format,
    truncate_utf8_bytes,
)
from locimem.errors import ValidationError
from locimem.identifiers import generate_uuidv7, validate_utc_datetime
from locimem.models import (
    EmbeddingPayload,
    EmbeddingResponse,
    IMAccessContext,
    ScopeFilter,
    TokenUsage,
)
from locimem.policy import ScopePolicy
from locimem.protocols import Clock, EmbeddingClient

logger = logging.getLogger(__name__)


def clock_now(clock: Clock) -> datetime:
    """Validate and normalize external Clock.now() output to UTC."""
    return validate_utc_datetime(clock.now())


def require_ctx(ctx: object) -> IMAccessContext:
    """Enforce IMAccessContext type at public engine entrypoints."""
    if not isinstance(ctx, IMAccessContext):
        raise ValidationError(f"ctx must be an IMAccessContext, got {type(ctx).__name__}")
    return ctx


def validate_scope_filter(
    scope_filter: object,
    tenant_id: str,
    *,
    method_name: str,
) -> ScopeFilter:
    """Validate ScopeFilter returned by an injected ScopePolicy."""
    if not isinstance(scope_filter, ScopeFilter):
        raise ValidationError(
            f"ScopePolicy.{method_name} must return ScopeFilter, got {type(scope_filter).__name__}"
        )
    if scope_filter.tenant_id != tenant_id:
        raise ValidationError("ScopeFilter.tenant_id does not match ctx.tenant_id")
    return scope_filter


def emit_recall_trace(observer: EngineObserver | None, trace: RecallTrace) -> None:
    """Dispatch a RecallTrace locally while isolating ordinary observer exceptions."""
    if observer is None:
        return
    try:
        observer.on_recall(trace)
    except Exception as exc:
        logger.warning(
            "Observer callback failed; ignoring error "
            "(callback=on_recall, trace_id=%s, error_type=%s)",
            trace.trace_id,
            type(exc).__name__,
        )
        return


def emit_cost_entry(observer: EngineObserver | None, entry: CostEntry) -> None:
    """Dispatch a CostEntry locally while isolating ordinary observer exceptions."""
    if observer is None:
        return
    try:
        observer.on_cost(entry)
    except Exception as exc:
        logger.warning(
            "Observer callback failed; ignoring error "
            "(callback=on_cost, trace_id=%s, error_type=%s)",
            entry.trace_id,
            type(exc).__name__,
        )
        return


def _normalize_model_id(model_id: str) -> str:
    cleaned = strip_control_and_format(model_id, preserve_newline=False).strip()
    truncated = truncate_utf8_bytes(cleaned, MAX_MODEL_ID_BYTES).strip()
    return truncated if truncated else "unknown"


def build_cost_entry(
    *,
    trace_id: str,
    tenant_id: str,
    operation: CostOperation,
    provider_kind: ProviderKind,
    model_id: str,
    usage: TokenUsage | None,
    prompt_texts: Sequence[str],
    completion_text: str | None = None,
    latency_ms: float,
    token_counter: SafeTokenCounter,
    created_at: datetime,
) -> CostEntry:
    """Build a zero-text CostEntry using provider TokenUsage or SafeTokenCounter fallback."""
    if usage is not None:
        prompt_tokens = usage.prompt_tokens
        cached_tokens = usage.cached_tokens
        completion_tokens = 0 if provider_kind == "embedding" else usage.completion_tokens
        estimated = False
    else:
        prompt_tokens = sum(token_counter.count(text) for text in prompt_texts)
        cached_tokens = 0
        completion_tokens = (
            0
            if provider_kind == "embedding"
            else (token_counter.count(completion_text) if completion_text else 0)
        )
        estimated = True

    safe_latency = float(latency_ms) if math.isfinite(latency_ms) and latency_ms >= 0.0 else 0.0

    return CostEntry(
        entry_id=generate_uuidv7(),
        trace_id=trace_id,
        tenant_id=tenant_id,
        operation=operation,
        provider_kind=provider_kind,
        model_id=_normalize_model_id(model_id),
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        completion_tokens=completion_tokens,
        estimated=estimated,
        latency_ms=safe_latency,
        created_at=created_at,
    )


async def embed_texts_with_degradation(
    *,
    embedding_client: EmbeddingClient | None,
    texts: Sequence[str],
    trace_id: str,
    tenant_id: str,
    operation: CostOperation,
    token_counter: SafeTokenCounter,
    clock: Clock,
    observer: EngineObserver | None,
) -> tuple[list[EmbeddingPayload] | None, bool]:
    """Embed texts with immediate cost metering and controlled degradation on ordinary errors."""
    if embedding_client is None:
        return (None, False)
    if not texts:
        return ([], False)

    start = time.perf_counter()
    try:
        response = await embedding_client.embed(texts)
    except Exception as exc:
        logger.warning(
            "Embedding call failed; degrading to lexical-only path "
            "(operation=%s, trace_id=%s, error_type=%s)",
            operation,
            trace_id,
            type(exc).__name__,
        )
        return (None, True)
    latency_ms = max(0.0, (time.perf_counter() - start) * 1000.0)

    try:
        validated = (
            response
            if isinstance(response, EmbeddingResponse)
            else EmbeddingResponse.model_validate(response)
        )
    except Exception as exc:
        logger.warning(
            "Embedding response invalid; degrading to lexical-only path "
            "(operation=%s, trace_id=%s, error_type=%s)",
            operation,
            trace_id,
            type(exc).__name__,
        )
        return (None, True)

    entry = build_cost_entry(
        trace_id=trace_id,
        tenant_id=tenant_id,
        operation=operation,
        provider_kind="embedding",
        model_id=validated.model_id,
        usage=validated.usage,
        prompt_texts=texts,
        latency_ms=latency_ms,
        token_counter=token_counter,
        created_at=clock_now(clock),
    )
    emit_cost_entry(observer, entry)

    if len(validated.vectors) != len(texts):
        logger.warning(
            "Embedding vector count mismatch; degrading to lexical-only path "
            "(operation=%s, trace_id=%s, expected=%d, actual=%d)",
            operation,
            trace_id,
            len(texts),
            len(validated.vectors),
        )
        return (None, True)

    payloads = [
        EmbeddingPayload(
            vector=vector,
            embedding_fingerprint=validated.embedding_fingerprint,
        )
        for vector in validated.vectors
    ]
    return (payloads, False)


def member_rate_limit_scope_filter(
    policy: ScopePolicy[IMAccessContext],
    ctx: IMAccessContext,
) -> ScopeFilter:
    """Build deduplicated channel + self write ScopeFilter without IM scope string parsing."""
    channel_scope = policy.channel_scope(ctx)
    self_scope = policy.write_scope(ctx, "self")
    exact_scopes = (channel_scope,) if channel_scope == self_scope else (channel_scope, self_scope)
    return ScopeFilter(
        tenant_id=ctx.tenant_id,
        exact_scopes=exact_scopes,
        scope_prefixes=(),
    )
