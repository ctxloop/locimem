# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""LLM-facing active memory tool schemas and fail-closed execution pipeline."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import timedelta
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, Field, Strict, StrictBool, StrictInt, StrictStr

from locimem.engine._models import (
    DEFAULT_FAMILY,
    MAX_REF_CHARS,
    TOOL_ERROR_MESSAGES,
    EngineConfig,
    EngineObserver,
    ToolCallResult,
    ToolDefinition,
    ToolErrorCode,
    TurnToolState,
)
from locimem.engine._providers import (
    clock_now,
    embed_texts_with_degradation,
    member_rate_limit_scope_filter,
    require_ctx,
    validate_scope_filter,
)
from locimem.engine._sanitization import (
    SafeTokenCounter,
    pack_memory_hits,
    parse_aware_iso_datetime,
    render_evidence_xml,
    sanitize_summary,
    sanitize_title,
)
from locimem.errors import ConflictError, NotFoundError, ValidationError
from locimem.identifiers import (
    MAX_SUMMARY_BYTES,
    MAX_TITLE_BYTES,
    format_artifact_ref,
    generate_uuidv7,
    parse_ref,
    validate_scope_id,
    validate_summary,
    validate_title,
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
    ExplicitAccessRequest,
    IMAccessContext,
    MutationAction,
    ScopeFilter,
    SearchRequest,
    TrustTier,
)
from locimem.models._base import FamilyStr, Utf8Str, _LociMemModel
from locimem.policy import ScopePolicy
from locimem.protocols import Clock, EmbeddingClient, MemoryStore, SearchIndex

_MAX_SEARCH_QUERY_CHARS = 512
_MIN_SEARCH_LIMIT = 1
_MAX_SEARCH_LIMIT = 20
_DEFAULT_SEARCH_LIMIT = 8
_MAX_SEARCH_FAMILIES = 8
_EXPLICIT_ACCESS_STRENGTH_DELTA = 0.25
_EXPLICIT_ACCESS_MAX_STRENGTH = 5.0

_KNOWN_TOOLS = frozenset(
    {
        "memory_search",
        "memory_read_evidence",
        "memory_remember",
        "memory_retire",
    }
)
_WRITE_TOOLS = frozenset({"memory_remember", "memory_retire"})

_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="memory_search",
        description=(
            "Search accessible long-term memories for the current conversation channel. "
            "Returns untrusted XML-wrapped memory summaries without reinforcing access strength."
        ),
        parameters={
            "type": "object",
            "additionalProperties": False,
            "required": ["query"],
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": _MAX_SEARCH_QUERY_CHARS,
                    "description": "Search query text.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": _MIN_SEARCH_LIMIT,
                    "maximum": _MAX_SEARCH_LIMIT,
                    "default": _DEFAULT_SEARCH_LIMIT,
                    "description": "Maximum number of candidate hits to retrieve.",
                },
                "families": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": _MAX_SEARCH_FAMILIES,
                    "uniqueItems": True,
                    "items": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 64,
                    },
                    "description": "Optional unique list of artifact families to filter.",
                },
                "include_sources": {
                    "type": "boolean",
                    "default": True,
                    "description": "Whether to allow whitelisted raw source fallback hits.",
                },
            },
        },
    ),
    ToolDefinition(
        name="memory_read_evidence",
        description=(
            "Read detailed evidence and linked raw chat sources for a recalled memory reference. "
            "Explicitly reinforces eligible active artifacts."
        ),
        parameters={
            "type": "object",
            "additionalProperties": False,
            "required": ["ref"],
            "properties": {
                "ref": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": MAX_REF_CHARS,
                    "description": "Canonical memory reference (FAMILY/UUIDv7 or source/UUIDv7).",
                },
            },
        },
    ),
    ToolDefinition(
        name="memory_remember",
        description=(
            "Save a new concise long-term memory for the current channel within your "
            "authorized visibility and kind."
        ),
        parameters={
            "type": "object",
            "additionalProperties": False,
            "required": ["visibility", "title", "summary"],
            "properties": {
                "visibility": {
                    "type": "string",
                    "enum": ["self", "shared"],
                    "description": "Target visibility: 'self' for personal or 'shared' for group.",
                },
                "kind": {
                    "type": "string",
                    "enum": ["fact", "constraint"],
                    "default": "fact",
                    "description": "Memory governance kind: 'fact' or 'constraint'.",
                },
                "title": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": MAX_TITLE_BYTES,
                    "description": "Concise single-line memory title (1..256 UTF-8 bytes).",
                },
                "summary": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": MAX_SUMMARY_BYTES,
                    "description": "Concise memory summary (1..4096 UTF-8 bytes).",
                },
                "valid_from": {
                    "type": ["string", "null"],
                    "minLength": 1,
                    "maxLength": 64,
                    "description": "Optional timezone-aware ISO-8601 timestamp; defaults to now.",
                },
            },
        },
    ),
    ToolDefinition(
        name="memory_retire",
        description=(
            "Soft-retire an active, unsuperseded memory artifact referenced by FAMILY/UUIDv7."
        ),
        parameters={
            "type": "object",
            "additionalProperties": False,
            "required": ["ref"],
            "properties": {
                "ref": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": MAX_REF_CHARS,
                    "description": "Canonical artifact reference (FAMILY/UUIDv7).",
                },
            },
        },
    ),
)


def get_tool_definitions() -> tuple[ToolDefinition, ...]:
    """Return the immutable tuple of the four LLM-facing active tool definitions."""
    return _TOOL_DEFINITIONS


def _tool_error(
    tool_name: str,
    error_code: ToolErrorCode,
    trace_id: str,
) -> ToolCallResult:
    return ToolCallResult(
        ok=False,
        tool_name=tool_name,
        error_code=error_code,
        message=TOOL_ERROR_MESSAGES[error_code],
        content=None,
        data={},
        trace_id=trace_id,
    )


def _validate_search_query(value: str) -> str:
    validate_utf8_str(value, field_name="query")
    if not value.strip() or len(value) > _MAX_SEARCH_QUERY_CHARS:
        raise ValidationError("query must be non-empty and within length limit")
    return value


def _validate_unique_families(values: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    if not (1 <= len(values) <= _MAX_SEARCH_FAMILIES) or len(set(values)) != len(values):
        raise ValidationError("families must contain 1..8 unique family names")
    return tuple(values)


def _validate_ref_len(value: str) -> str:
    validate_utf8_str(value, field_name="ref")
    if not (1 <= len(value) <= MAX_REF_CHARS):
        raise ValidationError("ref length out of bounds")
    return value


class _SearchArgs(_LociMemModel):
    query: Annotated[StrictStr, AfterValidator(_validate_search_query)]
    limit: Annotated[StrictInt, Field(ge=_MIN_SEARCH_LIMIT, le=_MAX_SEARCH_LIMIT)] = (
        _DEFAULT_SEARCH_LIMIT
    )
    families: Annotated[
        Annotated[list[FamilyStr], Strict()] | Annotated[tuple[FamilyStr, ...], Strict()],
        AfterValidator(_validate_unique_families),
    ] = ()
    include_sources: StrictBool = True


class _RefArgs(_LociMemModel):
    ref: Annotated[StrictStr, AfterValidator(_validate_ref_len)]


class _RememberArgs(_LociMemModel):
    visibility: Literal["self", "shared"]
    kind: Literal["fact", "constraint"] = "fact"
    title: Utf8Str
    summary: Utf8Str
    valid_from: StrictStr | None = None


def _parse_tool_args[T: _LociMemModel](
    model_cls: type[T], arguments: Mapping[str, Any]
) -> T | None:
    try:
        return model_cls.model_validate(dict(arguments))
    except ValidationError:
        return None


async def execute_tool_impl(
    *,
    ctx: IMAccessContext,
    tool_name: str,
    arguments: Mapping[str, Any],
    trigger_source_id: str | None,
    turn_state: TurnToolState | None,
    store: MemoryStore,
    search_index: SearchIndex,
    policy: ScopePolicy[IMAccessContext],
    embedding_client: EmbeddingClient | None,
    token_counter: SafeTokenCounter,
    clock: Clock,
    observer: EngineObserver | None,
    config: EngineConfig,
    write_rate_lock: asyncio.Lock,
) -> ToolCallResult:
    """Execute one LLM active tool call with shared 4-step synchronous entry guard."""
    # Validate out-of-band host bindings synchronously before the first await
    require_ctx(ctx)
    channel_scope = validate_scope_id(policy.channel_scope(ctx))
    read_filter = validate_scope_filter(
        policy.read_filter(ctx),
        ctx.tenant_id,
        method_name="read_filter",
    )
    if ctx.channel_kind == "system" or ctx.sender_trust_tier == TrustTier.system:
        raise ValidationError("system context is forbidden in active tools")
    if turn_state is not None and not isinstance(turn_state, TurnToolState):
        raise ValidationError(
            f"turn_state must be a TurnToolState or None, got {type(turn_state).__name__}"
        )
    if tool_name == "memory_remember" and trigger_source_id is not None:
        validate_uuidv7(trigger_source_id)

    trace_id = generate_uuidv7()

    # Collapse unknown tool names to "unknown" without echoing raw strings
    if not isinstance(tool_name, str) or tool_name not in _KNOWN_TOOLS:
        return _tool_error("unknown", "unknown_tool", trace_id)

    # Synchronously reserve per-turn slots before any await
    if turn_state is not None:
        reserved = turn_state._reserve(
            is_write=(tool_name in _WRITE_TOOLS),
            max_calls=config.max_tool_calls,
            max_writes=config.max_tool_writes,
        )
        if not reserved:
            return _tool_error(tool_name, "turn_limit_exceeded", trace_id)

    # Validate LLM arguments and dispatch
    if not isinstance(arguments, Mapping):
        return _tool_error(tool_name, "invalid_arguments", trace_id)

    if tool_name == "memory_search":
        return await _run_memory_search(
            ctx=ctx,
            read_filter=read_filter,
            arguments=arguments,
            trace_id=trace_id,
            search_index=search_index,
            embedding_client=embedding_client,
            token_counter=token_counter,
            clock=clock,
            observer=observer,
            config=config,
        )

    if tool_name == "memory_read_evidence":
        return await _run_memory_read_evidence(
            ctx=ctx,
            read_filter=read_filter,
            arguments=arguments,
            trace_id=trace_id,
            store=store,
            clock=clock,
        )

    if tool_name == "memory_remember":
        return await _run_memory_remember(
            ctx=ctx,
            channel_scope=channel_scope,
            arguments=arguments,
            trigger_source_id=trigger_source_id,
            trace_id=trace_id,
            store=store,
            policy=policy,
            embedding_client=embedding_client,
            token_counter=token_counter,
            clock=clock,
            observer=observer,
            config=config,
            write_rate_lock=write_rate_lock,
        )

    return await _run_memory_retire(
        ctx=ctx,
        read_filter=read_filter,
        arguments=arguments,
        trace_id=trace_id,
        store=store,
        policy=policy,
    )


async def _run_memory_search(
    *,
    ctx: IMAccessContext,
    read_filter: ScopeFilter,
    arguments: Mapping[str, Any],
    trace_id: str,
    search_index: SearchIndex,
    embedding_client: EmbeddingClient | None,
    token_counter: SafeTokenCounter,
    clock: Clock,
    observer: EngineObserver | None,
    config: EngineConfig,
) -> ToolCallResult:
    args = _parse_tool_args(_SearchArgs, arguments)
    if args is None:
        return _tool_error("memory_search", "invalid_arguments", trace_id)
    families = tuple(args.families) if args.families else None

    now = clock_now(clock)
    effective_include_sources = args.include_sources and config.source_fallback
    max_per_sender = config.max_per_sender if ctx.channel_kind == "group" else None

    payloads, _degraded = await embed_texts_with_degradation(
        embedding_client=embedding_client,
        texts=[args.query],
        trace_id=trace_id,
        tenant_id=ctx.tenant_id,
        operation="memory_search",
        token_counter=token_counter,
        clock=clock,
        observer=observer,
    )
    query_embedding = payloads[0] if payloads else None

    response = await search_index.search(
        SearchRequest(
            scope_filter=read_filter,
            now=now,
            query=args.query,
            query_embedding=query_embedding,
            families=families,
            limit=args.limit,
            include_sources=effective_include_sources,
            max_per_sender=max_per_sender,
        )
    )

    packed_hits, memories_xml, _budget_skipped = pack_memory_hits(
        response.hits,
        token_budget=config.recall_token_budget,
        token_counter=token_counter,
    )
    source_fallback_used = any(hit.record_type == "source" for hit in packed_hits)
    return ToolCallResult(
        ok=True,
        tool_name="memory_search",
        error_code=None,
        message="Memory search completed.",
        content=memories_xml,
        data={
            "hit_count": len(packed_hits),
            "source_fallback_used": source_fallback_used,
        },
        trace_id=trace_id,
    )


async def _run_memory_read_evidence(
    *,
    ctx: IMAccessContext,
    read_filter: ScopeFilter,
    arguments: Mapping[str, Any],
    trace_id: str,
    store: MemoryStore,
    clock: Clock,
) -> ToolCallResult:
    args = _parse_tool_args(_RefArgs, arguments)
    if args is None:
        return _tool_error("memory_read_evidence", "invalid_arguments", trace_id)
    raw_ref = args.ref

    if ctx.sender_trust_tier == TrustTier.untrusted:
        return _tool_error("memory_read_evidence", "permission_denied", trace_id)

    try:
        _record_kind, _family, target_id = parse_ref(raw_ref)
    except ValidationError:
        return _tool_error("memory_read_evidence", "invalid_arguments", trace_id)

    record = await store.get_evidence(read_filter, raw_ref)
    if record is None:
        return _tool_error("memory_read_evidence", "not_found", trace_id)

    is_active_artifact = (
        record.record_type == "artifact"
        and record.status == ArtifactStatus.active
        and record.superseded_by is None
    )
    is_group_member_self_read = (
        ctx.channel_kind == "group"
        and record.trust_tier == TrustTier.member
        and ctx.sender_id in record.origin_sender_ids
    )
    if is_active_artifact and not is_group_member_self_read:
        await store.record_explicit_access(
            ExplicitAccessRequest(
                tenant_id=ctx.tenant_id,
                scope_id=record.scope_id,
                artifact_id=target_id,
                accessed_at=clock_now(clock),
                strength_delta=_EXPLICIT_ACCESS_STRENGTH_DELTA,
                max_strength=_EXPLICIT_ACCESS_MAX_STRENGTH,
            )
        )

    evidence_xml = render_evidence_xml(record)
    return ToolCallResult(
        ok=True,
        tool_name="memory_read_evidence",
        error_code=None,
        message="Evidence retrieved.",
        content=evidence_xml,
        data={
            "ref": record.ref,
            "record_type": record.record_type,
            "source_count": len(record.sources),
        },
        trace_id=trace_id,
    )


async def _run_memory_remember(
    *,
    ctx: IMAccessContext,
    channel_scope: str,
    arguments: Mapping[str, Any],
    trigger_source_id: str | None,
    trace_id: str,
    store: MemoryStore,
    policy: ScopePolicy[IMAccessContext],
    embedding_client: EmbeddingClient | None,
    token_counter: SafeTokenCounter,
    clock: Clock,
    observer: EngineObserver | None,
    config: EngineConfig,
    write_rate_lock: asyncio.Lock,
) -> ToolCallResult:
    args = _parse_tool_args(_RememberArgs, arguments)
    if args is None:
        return _tool_error("memory_remember", "invalid_arguments", trace_id)
    artifact_kind = ArtifactKind(args.kind)

    if ctx.sender_trust_tier == TrustTier.member:
        origin_trust_tier: Literal[TrustTier.member, TrustTier.scope_admin] = TrustTier.member
    elif ctx.sender_trust_tier == TrustTier.scope_admin:
        origin_trust_tier = TrustTier.scope_admin
    else:
        return _tool_error("memory_remember", "permission_denied", trace_id)

    try:
        clean_title = validate_title(sanitize_title(args.title))
        clean_summary = validate_summary(sanitize_summary(args.summary))
        parsed_valid_from = (
            parse_aware_iso_datetime(args.valid_from) if args.valid_from is not None else None
        )
    except ValidationError:
        return _tool_error("memory_remember", "invalid_arguments", trace_id)

    try:
        target_scope = validate_scope_id(policy.write_scope(ctx, args.visibility))
    except ValidationError:
        return _tool_error("memory_remember", "permission_denied", trace_id)

    decision = policy.authorize_write(ctx, target_scope, artifact_kind)
    if (
        not decision.allowed
        or decision.effective_trust_tier is None
        or decision.effective_decay_policy is None
    ):
        return _tool_error("memory_remember", "permission_denied", trace_id)

    effective_trust_tier = decision.effective_trust_tier
    effective_decay_policy = decision.effective_decay_policy

    # Embed outside write_rate_lock so slow network I/O never blocks concurrent writers
    payloads, _degraded = await embed_texts_with_degradation(
        embedding_client=embedding_client,
        texts=[f"{clean_title}\n{clean_summary}"],
        trace_id=trace_id,
        tenant_id=ctx.tenant_id,
        operation="memory_remember",
        token_counter=token_counter,
        clock=clock,
        observer=observer,
    )
    embedding = payloads[0] if payloads else None

    def _build_commit_request() -> CommitArtifactsRequest:
        now = clock_now(clock)
        artifact_id = generate_uuidv7()
        artifact = Artifact(
            artifact_id=artifact_id,
            tenant_id=ctx.tenant_id,
            scope_id=target_scope,
            family=DEFAULT_FAMILY,
            kind=artifact_kind,
            title=clean_title,
            summary=clean_summary,
            detail={},
            valid_from=parsed_valid_from if parsed_valid_from is not None else now,
            superseded_by=None,
            confidence=1.0,
            strength=1.0,
            last_accessed_at=None,
            status=ArtifactStatus.active,
            decay_policy=effective_decay_policy,
            trust_tier=effective_trust_tier,
            created_at=now,
        )
        lineage = ArtifactLineage(
            artifact_id=artifact_id,
            source_id=trigger_source_id,
            origin_sender_id=ctx.sender_id,
            origin_trust_tier=origin_trust_tier,
        )
        return CommitArtifactsRequest(
            tenant_id=ctx.tenant_id,
            items=(
                ArtifactCommitItem(
                    artifact=artifact,
                    lineages=(lineage,),
                    supersedes=(),
                    embedding=embedding,
                    source_scope_id=channel_scope if trigger_source_id is not None else None,
                ),
            ),
            mark_sources_processed=(),
        )

    if ctx.sender_trust_tier == TrustTier.member:
        rate_filter = member_rate_limit_scope_filter(policy, ctx)
        async with write_rate_lock:
            since = clock_now(clock) - timedelta(seconds=config.member_write_window_s)
            recent_writes = await store.count_recent_writes(
                rate_filter,
                ctx.sender_id,
                since,
                trust_tier=TrustTier.member,
            )
            if recent_writes >= config.member_write_limit:
                return _tool_error("memory_remember", "rate_limit_exceeded", trace_id)
            committed = await store.commit_artifacts(_build_commit_request())
    else:
        committed = await store.commit_artifacts(_build_commit_request())

    saved = committed[0]
    ref = format_artifact_ref(saved.family, saved.artifact_id)
    return ToolCallResult(
        ok=True,
        tool_name="memory_remember",
        error_code=None,
        message="Memory saved.",
        content=ref,
        data={
            "ref": ref,
            "artifact_id": saved.artifact_id,
            "scope_id": saved.scope_id,
            "kind": saved.kind.value,
        },
        trace_id=trace_id,
    )


async def _run_memory_retire(
    *,
    ctx: IMAccessContext,
    read_filter: ScopeFilter,
    arguments: Mapping[str, Any],
    trace_id: str,
    store: MemoryStore,
    policy: ScopePolicy[IMAccessContext],
) -> ToolCallResult:
    args = _parse_tool_args(_RefArgs, arguments)
    if args is None:
        return _tool_error("memory_retire", "invalid_arguments", trace_id)
    raw_ref = args.ref

    if ctx.sender_trust_tier == TrustTier.untrusted:
        return _tool_error("memory_retire", "permission_denied", trace_id)

    try:
        record_kind, parsed_family, artifact_id = parse_ref(raw_ref)
    except ValidationError:
        return _tool_error("memory_retire", "invalid_arguments", trace_id)
    if record_kind != "artifact" or parsed_family is None:
        return _tool_error("memory_retire", "invalid_arguments", trace_id)

    state = await store.get_artifact(read_filter, artifact_id)
    if state is None or state.artifact.family != parsed_family:
        return _tool_error("memory_retire", "not_found", trace_id)

    # Authorize BEFORE checking active/superseded status to close status-probing side channels
    target = ArtifactMutationTarget(
        tenant_id=state.artifact.tenant_id,
        scope_id=state.artifact.scope_id,
        kind=state.artifact.kind,
        trust_tier=state.artifact.trust_tier,
        origin_sender_ids=state.origin_sender_ids,
    )
    decision = policy.authorize_mutation(ctx, target, MutationAction.retire)
    if not decision.allowed:
        return _tool_error("memory_retire", "permission_denied", trace_id)

    if state.artifact.status != ArtifactStatus.active or state.artifact.superseded_by is not None:
        return _tool_error("memory_retire", "conflict", trace_id)

    try:
        retired = await store.retire_artifact(
            ctx.tenant_id,
            state.artifact.scope_id,
            state.artifact.artifact_id,
        )
    except ConflictError:
        return _tool_error("memory_retire", "conflict", trace_id)
    except NotFoundError:
        return _tool_error("memory_retire", "not_found", trace_id)

    retired_ref = format_artifact_ref(retired.family, retired.artifact_id)
    return ToolCallResult(
        ok=True,
        tool_name="memory_retire",
        error_code=None,
        message="Memory retired.",
        content=retired_ref,
        data={
            "ref": retired_ref,
            "artifact_id": retired.artifact_id,
            "scope_id": retired.scope_id,
        },
        trace_id=trace_id,
    )
