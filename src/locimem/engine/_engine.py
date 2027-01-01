# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Daemon-free async facade LociMemEngine for online recall, tools, extraction, and admin."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Literal

from locimem.engine._extraction import ExtractionBackoffTracker, run_extraction_batch_impl
from locimem.engine._models import (
    ABSTENTION_NOTICE,
    DEFAULT_FAMILY,
    EngineConfig,
    EngineObserver,
    ExtractionResult,
    RecallTrace,
    ToolCallResult,
    ToolDefinition,
    TurnToolState,
)
from locimem.engine._providers import (
    clock_now,
    embed_texts_with_degradation,
    emit_recall_trace,
    require_ctx,
    validate_scope_filter,
)
from locimem.engine._sanitization import (
    SafeTokenCounter,
    pack_memory_hits,
    render_recall_context,
    sanitize_summary,
    sanitize_title,
    validate_json_depth,
)
from locimem.engine._tools import execute_tool_impl, get_tool_definitions
from locimem.errors import ConflictError, NotFoundError, StorageError, ValidationError
from locimem.identifiers import (
    generate_uuidv7,
    validate_family,
    validate_scope_id,
    validate_strict_json_object,
    validate_summary,
    validate_title,
    validate_utc_datetime,
    validate_utf8_str,
    validate_uuidv7,
)
from locimem.models import (
    Artifact,
    ArtifactCommitItem,
    ArtifactKind,
    ArtifactLineage,
    ArtifactMutationTarget,
    ArtifactStatus,
    CommitArtifactsRequest,
    DecayPolicy,
    IMAccessContext,
    MutationAction,
    ProcessedState,
    RecallPayload,
    ScopeFilter,
    SearchRequest,
    SourceEvent,
    TrustTier,
)
from locimem.policy import IMScopePolicy, ScopePolicy
from locimem.protocols import (
    Clock,
    EmbeddingClient,
    LLMClient,
    MemoryStore,
    SearchIndex,
    TokenCounter,
)
from locimem.runtime import MonotonicUTCClock

_MAX_ADMIN_DETAIL_DEPTH = 16


def _require_system_ctx(ctx: IMAccessContext) -> None:
    require_ctx(ctx)
    if ctx.channel_kind != "system" or ctx.sender_trust_tier != TrustTier.system:
        raise ValidationError(
            "Privileged admin operations require channel_kind=='system' "
            "and sender_trust_tier==TrustTier.system"
        )


def _require_instance[T](value: Any, expected: type[T], name: str) -> T:
    if not isinstance(value, expected):
        raise ValidationError(
            f"{name} must implement {expected.__name__}, got {type(value).__name__}"
        )
    return value


def _validate_artifact_kind(kind: ArtifactKind) -> ArtifactKind:
    if isinstance(kind, ArtifactKind):
        return kind
    if isinstance(kind, str):
        try:
            return ArtifactKind(kind)
        except ValueError as exc:
            raise ValidationError(f"Invalid artifact kind: {kind!r}") from exc
    raise ValidationError(f"Invalid artifact kind: {kind!r}")


class LociMemEngine:
    """Daemon-free async memory engine composing storage, policy, providers, and observer hooks."""

    def __init__(
        self,
        store: MemoryStore,
        *,
        search_index: SearchIndex | None = None,
        policy: ScopePolicy[IMAccessContext] | None = None,
        llm_client: LLMClient | None = None,
        embedding_client: EmbeddingClient | None = None,
        token_counter: TokenCounter | None = None,
        clock: Clock | None = None,
        observer: EngineObserver | None = None,
        config: EngineConfig | None = None,
    ) -> None:
        self._store: MemoryStore = _require_instance(store, MemoryStore, "store")
        self._search_index: SearchIndex = (
            _require_instance(store, SearchIndex, "store")
            if search_index is None
            else _require_instance(search_index, SearchIndex, "search_index")
        )
        self._policy: ScopePolicy[IMAccessContext] = (
            IMScopePolicy() if policy is None else _require_instance(policy, ScopePolicy, "policy")
        )
        self._llm_client: LLMClient | None = (
            None if llm_client is None else _require_instance(llm_client, LLMClient, "llm_client")
        )
        self._embedding_client: EmbeddingClient | None = (
            None
            if embedding_client is None
            else _require_instance(embedding_client, EmbeddingClient, "embedding_client")
        )
        self._token_counter = SafeTokenCounter(
            None
            if token_counter is None
            else _require_instance(token_counter, TokenCounter, "token_counter")
        )
        self._clock: Clock = (
            MonotonicUTCClock() if clock is None else _require_instance(clock, Clock, "clock")
        )
        self._observer: EngineObserver | None = (
            None if observer is None else _require_instance(observer, EngineObserver, "observer")
        )
        self._config: EngineConfig = (
            EngineConfig() if config is None else _require_instance(config, EngineConfig, "config")
        )

        self._batch_lock = asyncio.Lock()
        self._write_rate_lock = asyncio.Lock()
        self._backoff_tracker = ExtractionBackoffTracker()

    @property
    def config(self) -> EngineConfig:
        """Read-only frozen engine configuration."""
        return self._config

    async def ingest_source(
        self,
        ctx: IMAccessContext,
        *,
        role: Literal["user", "assistant"],
        content: str,
        assistant_sender_id: str | None = None,
        sender_name_snapshot: str | None = None,
        metadata: dict[str, Any] | None = None,
        source_id: str | None = None,
        created_at: datetime | None = None,
    ) -> SourceEvent:
        """Persist one raw IM message event with explicit extraction whitelist state."""
        require_ctx(ctx)

        scope_id = validate_scope_id(self._policy.channel_scope(ctx))
        if ctx.sender_trust_tier == TrustTier.system:
            raise ValidationError("system trust tier is forbidden in ingest_source")

        if role not in ("user", "assistant"):
            raise ValidationError(f"role must be 'user' or 'assistant', got {role!r}")

        if role == "user":
            if assistant_sender_id is not None:
                raise ValidationError("assistant_sender_id is forbidden when role=='user'")
            effective_sender_id = ctx.sender_id
        else:
            effective_sender_id = (
                assistant_sender_id if assistant_sender_id is not None else ctx.sender_id
            )

        processed_state = (
            ProcessedState.pending
            if role == "user" and ctx.sender_trust_tier > TrustTier.untrusted
            else ProcessedState.skipped
        )
        effective_source_id = source_id if source_id is not None else generate_uuidv7()
        effective_created_at = created_at if created_at is not None else clock_now(self._clock)
        effective_metadata: dict[str, Any] = {} if metadata is None else metadata

        source = SourceEvent(
            source_id=effective_source_id,
            tenant_id=ctx.tenant_id,
            scope_id=scope_id,
            sender_id=effective_sender_id,
            sender_name_snapshot=sender_name_snapshot,
            sender_trust_tier=ctx.sender_trust_tier,
            role=role,
            content=content,
            metadata=effective_metadata,
            processed_state=processed_state,
            created_at=effective_created_at,
        )
        await self._store.append_source(source)
        return source

    async def recall(
        self,
        ctx: IMAccessContext,
        query: str,
        *,
        families: Sequence[str] | None = None,
        token_budget: int | None = None,
        include_sources: bool | None = None,
        check_abstention: bool = False,
    ) -> RecallPayload:
        """Run the six-stage acyclic online recall pipeline with zero passive reinforcement."""
        t_start = time.perf_counter()
        now = clock_now(self._clock)
        trace_id = generate_uuidv7()

        require_ctx(ctx)

        # Fail-closed out-of-band policy validation with policy_error trace emission
        resolved_scope: str | None = None
        try:
            resolved_scope = validate_scope_id(self._policy.channel_scope(ctx))
            read_filter = validate_scope_filter(
                self._policy.read_filter(ctx),
                ctx.tenant_id,
                method_name="read_filter",
            )
        except Exception:
            total_ms = max(0.0, (time.perf_counter() - t_start) * 1000.0)
            emit_recall_trace(
                self._observer,
                RecallTrace(
                    trace_id=trace_id,
                    tenant_id=ctx.tenant_id,
                    scope_id=resolved_scope,
                    latencies_ms={"total_ms": total_ms},
                    error_reason="policy_error",
                    created_at=now,
                ),
            )
            raise

        validate_utf8_str(query, field_name="query")

        families_tuple: tuple[str, ...] | None = None
        if families is not None:
            if isinstance(families, (str, bytes)) or not isinstance(families, Sequence):
                raise ValidationError("families must be a non-empty sequence of family names")
            if len(families) == 0:
                raise ValidationError("families must be non-empty when provided")
            deduped: list[str] = []
            seen: set[str] = set()
            for fam in families:
                validated_fam = validate_family(fam)
                if validated_fam not in seen:
                    seen.add(validated_fam)
                    deduped.append(validated_fam)
            families_tuple = tuple(deduped)

        if token_budget is None:
            effective_budget = self._config.recall_token_budget
        else:
            if type(token_budget) is not int or token_budget < 1:
                raise ValidationError("token_budget must be an integer >= 1")
            effective_budget = token_budget

        if include_sources is not None and type(include_sources) is not bool:
            raise ValidationError("include_sources must be a bool or None")
        if type(check_abstention) is not bool:
            raise ValidationError("check_abstention must be a bool")

        # Blank-query short-circuit
        if not query.strip():
            abstained = check_abstention
            context = render_recall_context("", abstained=abstained)
            abstention_hint = ABSTENTION_NOTICE if abstained else None
            payload = RecallPayload(
                hits=[],
                context=context,
                abstention_hint=abstention_hint,
                trace_id=trace_id,
            )
            total_ms = max(0.0, (time.perf_counter() - t_start) * 1000.0)
            emit_recall_trace(
                self._observer,
                RecallTrace(
                    trace_id=trace_id,
                    tenant_id=ctx.tenant_id,
                    scope_id=resolved_scope,
                    total_candidates=0,
                    capped_hits=0,
                    hit_refs=(),
                    budget_skipped=0,
                    abstained=abstained,
                    source_fallback_used=False,
                    embedding_degraded=False,
                    latencies_ms={"total_ms": total_ms},
                    error_reason=None,
                    created_at=now,
                ),
            )
            return payload

        # Optional query embedding with controlled degradation
        t_embed_start = time.perf_counter()
        payloads, embedding_degraded = await embed_texts_with_degradation(
            embedding_client=self._embedding_client,
            texts=[query],
            trace_id=trace_id,
            tenant_id=ctx.tenant_id,
            operation="recall",
            token_counter=self._token_counter,
            clock=self._clock,
            observer=self._observer,
        )
        embed_ms = max(0.0, (time.perf_counter() - t_embed_start) * 1000.0)
        query_embedding = payloads[0] if payloads else None

        # Hybrid search with zero passive reinforcement; fail-closed on StorageError
        max_per_sender = self._config.max_per_sender if ctx.channel_kind == "group" else None
        effective_include_sources = (
            self._config.source_fallback
            if include_sources is None
            else (include_sources and self._config.source_fallback)
        )
        search_request = SearchRequest(
            scope_filter=read_filter,
            now=now,
            query=query,
            query_embedding=query_embedding,
            families=families_tuple,
            limit=self._config.recall_limit,
            include_sources=effective_include_sources,
            max_per_sender=max_per_sender,
        )
        try:
            search_response = await self._search_index.search(search_request)
        except StorageError:
            total_ms = max(0.0, (time.perf_counter() - t_start) * 1000.0)
            error_latencies: dict[str, float] = {"total_ms": total_ms}
            if self._embedding_client is not None:
                error_latencies["embed_ms"] = embed_ms
            emit_recall_trace(
                self._observer,
                RecallTrace(
                    trace_id=trace_id,
                    tenant_id=ctx.tenant_id,
                    scope_id=resolved_scope,
                    embedding_degraded=embedding_degraded,
                    latencies_ms=error_latencies,
                    error_reason="storage_error",
                    created_at=now,
                ),
            )
            raise

        # Single-pass sanitization/XML wrapping and acyclic whole-item skip packing
        packed_hits, memories_xml, budget_skipped = pack_memory_hits(
            search_response.hits,
            token_budget=effective_budget,
            token_counter=self._token_counter,
        )

        # Out-of-boundary abstention notice and zero-text RecallTrace emission
        abstained = check_abstention and (not packed_hits or packed_hits[0].score <= 0.0)
        context = render_recall_context(memories_xml, abstained=abstained)
        abstention_hint = ABSTENTION_NOTICE if abstained else None
        payload = RecallPayload(
            hits=packed_hits,
            context=context,
            abstention_hint=abstention_hint,
            trace_id=trace_id,
        )

        total_ms = max(0.0, (time.perf_counter() - t_start) * 1000.0)
        merged_latencies: dict[str, float] = {
            f"search_{key}": value for key, value in search_response.latencies_ms.items()
        }
        if self._embedding_client is not None:
            merged_latencies["embed_ms"] = embed_ms
        merged_latencies["total_ms"] = total_ms

        emit_recall_trace(
            self._observer,
            RecallTrace(
                trace_id=trace_id,
                tenant_id=ctx.tenant_id,
                scope_id=resolved_scope,
                total_candidates=search_response.total_candidates,
                capped_hits=search_response.capped_hits,
                hit_refs=tuple(hit.ref for hit in packed_hits),
                budget_skipped=budget_skipped,
                abstained=abstained,
                source_fallback_used=payload.source_fallback_used,
                embedding_degraded=embedding_degraded,
                latencies_ms=merged_latencies,
                error_reason=None,
                created_at=now,
            ),
        )
        return payload

    def tool_definitions(self) -> tuple[ToolDefinition, ...]:
        """Return immutable schema definitions for the four LLM-facing active memory tools."""
        return get_tool_definitions()

    async def execute_tool(
        self,
        ctx: IMAccessContext,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        trigger_source_id: str | None = None,
        turn_state: TurnToolState | None = None,
    ) -> ToolCallResult:
        """Dispatch one LLM active tool call under out-of-band host context binding."""
        return await execute_tool_impl(
            ctx=ctx,
            tool_name=tool_name,
            arguments=arguments,
            trigger_source_id=trigger_source_id,
            turn_state=turn_state,
            store=self._store,
            search_index=self._search_index,
            policy=self._policy,
            embedding_client=self._embedding_client,
            token_counter=self._token_counter,
            clock=self._clock,
            observer=self._observer,
            config=self._config,
            write_rate_lock=self._write_rate_lock,
        )

    async def run_extraction_batch(
        self,
        *,
        tenant_id: str = "default",
        scope_id: str | None = None,
        max_sources: int | None = None,
    ) -> list[ExtractionResult]:
        """Run one serialized single-source extraction batch over pending whitelisted sources."""
        if self._llm_client is None:
            raise ValidationError("run_extraction_batch requires an injected llm_client")
        return await run_extraction_batch_impl(
            store=self._store,
            search_index=self._search_index,
            policy=self._policy,
            llm_client=self._llm_client,
            embedding_client=self._embedding_client,
            token_counter=self._token_counter,
            clock=self._clock,
            observer=self._observer,
            config=self._config,
            batch_lock=self._batch_lock,
            write_rate_lock=self._write_rate_lock,
            backoff_tracker=self._backoff_tracker,
            tenant_id=tenant_id,
            scope_id=scope_id,
            max_sources=max_sources,
        )

    async def admin_upsert_artifact(
        self,
        ctx: IMAccessContext,
        *,
        scope_id: str,
        family: str = DEFAULT_FAMILY,
        kind: ArtifactKind,
        title: str,
        summary: str,
        detail: dict[str, Any] | None = None,
        valid_from: datetime | None = None,
        confidence: float = 1.0,
        supersedes: Sequence[str] = (),
    ) -> Artifact:
        """Privileged system-only artifact upsert with sourceless lineage and anti-lockout."""
        _require_system_ctx(ctx)

        validated_scope_id = validate_scope_id(scope_id)
        validated_family = validate_family(family)
        validated_kind = _validate_artifact_kind(kind)

        effective_detail: dict[str, Any] = {} if detail is None else detail
        if not isinstance(effective_detail, dict):
            raise ValidationError(
                f"detail must be a dict or None, got {type(effective_detail).__name__}"
            )
        validate_json_depth(effective_detail, max_depth=_MAX_ADMIN_DETAIL_DEPTH)
        validate_strict_json_object(effective_detail)

        clean_title = validate_title(sanitize_title(title))
        clean_summary = validate_summary(sanitize_summary(summary))

        if (
            isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not math.isfinite(float(confidence))
            or not (0.0 <= float(confidence) <= 1.0)
        ):
            raise ValidationError("confidence must be a finite float in [0.0, 1.0]")
        validated_confidence = float(confidence)

        validated_valid_from = validate_utc_datetime(valid_from) if valid_from is not None else None

        write_decision = self._policy.authorize_write(ctx, validated_scope_id, validated_kind)
        if (
            not write_decision.allowed
            or write_decision.effective_trust_tier is None
            or write_decision.effective_decay_policy is None
        ):
            raise ValidationError(
                f"Admin artifact write rejected by scope policy: {write_decision.reason}"
            )
        effective_trust_tier = write_decision.effective_trust_tier
        effective_decay_policy = write_decision.effective_decay_policy

        if isinstance(supersedes, (str, bytes)) or not isinstance(supersedes, Sequence):
            raise ValidationError("supersedes must be a sequence of artifact UUIDv7 strings")
        seen_supersedes: set[str] = set()
        validated_supersedes_list: list[str] = []
        for target_id in supersedes:
            validated_id = validate_uuidv7(target_id)
            if validated_id in seen_supersedes:
                raise ValidationError(f"Duplicate supersede target artifact_id: {validated_id!r}")
            seen_supersedes.add(validated_id)
            validated_supersedes_list.append(validated_id)
        validated_supersedes = tuple(validated_supersedes_list)

        if validated_supersedes:
            target_filter = ScopeFilter(
                tenant_id=ctx.tenant_id,
                exact_scopes=(validated_scope_id,),
            )
            for target_id in validated_supersedes:
                state = await self._store.get_artifact(target_filter, target_id)
                if state is None:
                    raise NotFoundError(
                        f"Supersede target artifact_id not found in scope: {target_id!r}"
                    )
                if state.artifact.family != validated_family:
                    raise ValidationError(
                        f"Supersede target family mismatch: "
                        f"{state.artifact.family!r} != {validated_family!r}"
                    )
                target = ArtifactMutationTarget(
                    tenant_id=state.artifact.tenant_id,
                    scope_id=state.artifact.scope_id,
                    kind=state.artifact.kind,
                    trust_tier=state.artifact.trust_tier,
                    origin_sender_ids=state.origin_sender_ids,
                )
                mut_decision = self._policy.authorize_mutation(
                    ctx,
                    target,
                    MutationAction.supersede,
                    new_kind=validated_kind,
                )
                if not mut_decision.allowed or mut_decision.effective_trust_tier is None:
                    raise ValidationError(
                        f"Admin supersede rejected by scope policy: {mut_decision.reason}"
                    )
                if (
                    state.artifact.status != ArtifactStatus.active
                    or state.artifact.superseded_by is not None
                ):
                    raise ConflictError(
                        f"Supersede target {target_id!r} is not active and unsuperseded"
                    )
                if mut_decision.effective_trust_tier < effective_trust_tier:
                    effective_trust_tier = mut_decision.effective_trust_tier

        trace_id = generate_uuidv7()
        payloads, _degraded = await embed_texts_with_degradation(
            embedding_client=self._embedding_client,
            texts=[f"{clean_title}\n{clean_summary}"],
            trace_id=trace_id,
            tenant_id=ctx.tenant_id,
            operation="admin_upsert",
            token_counter=self._token_counter,
            clock=self._clock,
            observer=self._observer,
        )
        embedding = payloads[0] if payloads else None

        now = clock_now(self._clock)
        artifact_id = generate_uuidv7()
        artifact = Artifact(
            artifact_id=artifact_id,
            tenant_id=ctx.tenant_id,
            scope_id=validated_scope_id,
            family=validated_family,
            kind=validated_kind,
            title=clean_title,
            summary=clean_summary,
            detail=effective_detail,
            valid_from=validated_valid_from if validated_valid_from is not None else now,
            superseded_by=None,
            confidence=validated_confidence,
            strength=1.0,
            last_accessed_at=None,
            status=ArtifactStatus.active,
            decay_policy=effective_decay_policy,
            trust_tier=effective_trust_tier,
            created_at=now,
        )
        lineage = ArtifactLineage(
            artifact_id=artifact_id,
            source_id=None,
            origin_sender_id=ctx.sender_id,
            origin_trust_tier=TrustTier.system,
        )
        commit_request = CommitArtifactsRequest(
            tenant_id=ctx.tenant_id,
            items=(
                ArtifactCommitItem(
                    artifact=artifact,
                    lineages=(lineage,),
                    supersedes=validated_supersedes,
                    embedding=embedding,
                    source_scope_id=None,
                ),
            ),
            mark_sources_processed=(),
        )
        committed = await self._store.commit_artifacts(commit_request)
        return committed[0]

    def _validate_admin_artifact_target(
        self,
        ctx: IMAccessContext,
        scope_id: str,
        artifact_id: str,
    ) -> tuple[str, str]:
        _require_system_ctx(ctx)
        validated_scope_id = validate_scope_id(scope_id)
        validated_artifact_id = validate_uuidv7(artifact_id)
        decision = self._policy.authorize_write(ctx, validated_scope_id, ArtifactKind.fact)
        if not decision.allowed:
            raise ValidationError(f"Scope rejected by policy: {decision.reason}")
        return (validated_scope_id, validated_artifact_id)

    async def admin_retire_artifact(
        self,
        ctx: IMAccessContext,
        *,
        scope_id: str,
        artifact_id: str,
    ) -> Artifact:
        """Privileged system-only reversible soft retirement of an active artifact."""
        validated_scope_id, validated_artifact_id = self._validate_admin_artifact_target(
            ctx, scope_id, artifact_id
        )
        return await self._store.retire_artifact(
            ctx.tenant_id,
            validated_scope_id,
            validated_artifact_id,
        )

    async def admin_restore_artifact(
        self,
        ctx: IMAccessContext,
        *,
        scope_id: str,
        artifact_id: str,
    ) -> Artifact:
        """Privileged system-only restoration of a retired artifact."""
        validated_scope_id, validated_artifact_id = self._validate_admin_artifact_target(
            ctx, scope_id, artifact_id
        )
        return await self._store.restore_artifact(
            ctx.tenant_id,
            validated_scope_id,
            validated_artifact_id,
        )

    async def admin_purge_scope(
        self,
        ctx: IMAccessContext,
        *,
        scope_id: str,
    ) -> int:
        """Privileged system-only hard purge across a complete policy-resolved scope boundary."""
        _require_system_ctx(ctx)
        validated_scope_id = validate_scope_id(scope_id)
        purge_filter = validate_scope_filter(
            self._policy.purge_filter(ctx.tenant_id, validated_scope_id),
            ctx.tenant_id,
            method_name="purge_filter",
        )
        return await self._store.purge_scopes(purge_filter)

    async def admin_prune_unreferenced_sources(
        self,
        ctx: IMAccessContext,
        *,
        scope_id: str,
        older_than: datetime,
    ) -> int:
        """Privileged system-only pruning of unreferenced channel sources older than cutoff."""
        _require_system_ctx(ctx)
        validated_scope_id = validate_scope_id(scope_id)
        validated_older_than = validate_utc_datetime(older_than)
        self._policy.purge_filter(ctx.tenant_id, validated_scope_id)
        decision = self._policy.authorize_write(ctx, validated_scope_id, ArtifactKind.fact)
        if not decision.allowed or decision.effective_decay_policy == DecayPolicy.none:
            raise ValidationError(
                "admin_prune_unreferenced_sources requires a channel scope supporting sources"
            )
        return await self._store.prune_unreferenced_sources(
            ctx.tenant_id,
            validated_scope_id,
            validated_older_than,
        )
