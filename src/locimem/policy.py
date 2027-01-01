# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""ScopePolicy protocols and four-quadrant IMScopePolicy implementation."""

from __future__ import annotations

from typing import Literal, Protocol, runtime_checkable

from locimem.errors import ValidationError
from locimem.identifiers import (
    _split_scope_id,
    encode_scope_segment,
    validate_group_id,
    validate_persona_id,
    validate_platform,
    validate_scope_id,
    validate_sender_id,
    validate_tenant_id,
)
from locimem.models import (
    ArtifactKind,
    ArtifactMutationTarget,
    DecayPolicy,
    IMAccessContext,
    MutationAction,
    ScopeFilter,
    SourceEvent,
    TrustTier,
    WriteDecision,
)

__all__ = [
    "IMScopePolicy",
    "ScopePolicy",
]

type _TrustedTier = Literal[TrustTier.member, TrustTier.scope_admin, TrustTier.system]

type _ParsedIMScope = (
    tuple[Literal["persona"], str]
    | tuple[Literal["dm"], str, str]
    | tuple[Literal["group"], str, str]
    | tuple[Literal["group_user"], str, str, str]
)


@runtime_checkable
class ScopePolicy[Ctx](Protocol):
    """Single coarse-grained policy protocol for scope isolation and write authorization."""

    def read_filter(self, ctx: Ctx) -> ScopeFilter: ...

    def extraction_filter(self, ctx: Ctx) -> ScopeFilter: ...

    def purge_filter(self, tenant_id: str, scope_id: str) -> ScopeFilter: ...

    def channel_scope(self, ctx: Ctx) -> str: ...

    def write_scope(self, ctx: Ctx, visibility: Literal["self", "shared"]) -> str: ...

    def context_from_source(self, source: SourceEvent) -> Ctx: ...

    def authorize_write(
        self,
        ctx: Ctx,
        scope_id: str,
        kind: ArtifactKind,
    ) -> WriteDecision: ...

    def authorize_mutation(
        self,
        ctx: Ctx,
        target: ArtifactMutationTarget,
        action: MutationAction,
        new_kind: ArtifactKind | None = None,
    ) -> WriteDecision: ...


def _require_ctx(ctx: object) -> IMAccessContext:
    if not isinstance(ctx, IMAccessContext):
        raise ValidationError(f"ctx must be an IMAccessContext, got {type(ctx).__name__}")
    return ctx


def _require_source(source: object) -> SourceEvent:
    if not isinstance(source, SourceEvent):
        raise ValidationError(f"source must be a SourceEvent, got {type(source).__name__}")
    return source


def _require_target(target: object) -> ArtifactMutationTarget:
    if not isinstance(target, ArtifactMutationTarget):
        raise ValidationError(
            f"target must be an ArtifactMutationTarget, got {type(target).__name__}"
        )
    return target


def _build_scope(*segments: str) -> str:
    return validate_scope_id(":".join(encode_scope_segment(s) for s in segments))


def _parse_im_scope(scope_id: str) -> _ParsedIMScope:
    parts, decoded = _split_scope_id(scope_id)
    if len(parts) == 2 and parts[0] == "persona":
        return ("persona", validate_persona_id(decoded[1]))
    if len(parts) == 3 and parts[0] == "dm":
        return ("dm", validate_platform(decoded[1]), validate_sender_id(decoded[2]))
    if len(parts) == 3 and parts[0] == "group":
        return ("group", validate_platform(decoded[1]), validate_group_id(decoded[2]))
    if len(parts) == 5 and parts[0] == "group" and parts[3] == "user":
        return (
            "group_user",
            validate_platform(decoded[1]),
            validate_group_id(decoded[2]),
            validate_sender_id(decoded[4]),
        )
    raise ValidationError(f"Scope does not match closed IM four-quadrant grammar: {scope_id!r}")


def _deny(reason: str) -> WriteDecision:
    return WriteDecision(allowed=False, reason=reason)


def _allow_write(
    trust_tier: _TrustedTier,
    decay_policy: DecayPolicy,
    reason: str,
) -> WriteDecision:
    return WriteDecision(
        allowed=True,
        effective_trust_tier=trust_tier,
        effective_decay_policy=decay_policy,
        reason=reason,
    )


def _allow_retire(reason: str) -> WriteDecision:
    return WriteDecision(allowed=True, reason=reason)


def _channel_scope(ctx: IMAccessContext) -> tuple[Literal["group", "dm"], str]:
    if ctx.channel_kind == "group":
        if ctx.platform is None or ctx.group_id is None:
            raise ValidationError("group channel requires non-null platform and group_id")
        return ("group", _build_scope("group", ctx.platform, ctx.group_id))
    if ctx.channel_kind == "dm":
        if ctx.platform is None:
            raise ValidationError("dm channel requires non-null platform")
        return ("dm", _build_scope("dm", ctx.platform, ctx.sender_id))
    raise ValidationError("channel_kind='system' has no online channel scope")


def _authorize_write_parsed(
    ctx: IMAccessContext,
    parsed: _ParsedIMScope,
    kind: ArtifactKind,
) -> WriteDecision:
    if ctx.sender_trust_tier == TrustTier.untrusted:
        return _deny("untrusted_tier")

    decay = (
        DecayPolicy.none
        if kind == ArtifactKind.constraint or parsed[0] == "persona"
        else DecayPolicy.episodic
    )

    if ctx.channel_kind == "system":
        if parsed[0] == "persona":
            return _allow_write(TrustTier.system, decay, "allowed_system_persona")
        if parsed[0] == "group":
            return _allow_write(TrustTier.system, decay, "allowed_system_group")
        if parsed[0] == "group_user":
            if kind == ArtifactKind.constraint:
                return _deny("constraint_forbidden_in_user_scope")
            return _allow_write(TrustTier.member, decay, "allowed_system_group_user")
        return _allow_write(TrustTier.member, decay, "allowed_system_dm")

    if ctx.channel_kind == "group":
        if parsed[0] == "group" and parsed[1] == ctx.platform and parsed[2] == ctx.group_id:
            if kind == ArtifactKind.constraint:
                if ctx.sender_trust_tier == TrustTier.scope_admin:
                    return _allow_write(TrustTier.scope_admin, decay, "allowed_group_constraint")
                return _deny("constraint_requires_scope_admin")
            tier: _TrustedTier = (
                TrustTier.scope_admin
                if ctx.sender_trust_tier == TrustTier.scope_admin
                else TrustTier.member
            )
            return _allow_write(tier, decay, "allowed_group_fact")
        if (
            parsed[0] == "group_user"
            and parsed[1] == ctx.platform
            and parsed[2] == ctx.group_id
            and parsed[3] == ctx.sender_id
        ):
            if kind == ArtifactKind.constraint:
                return _deny("constraint_forbidden_in_user_scope")
            return _allow_write(TrustTier.member, decay, "allowed_group_user_fact")
        return _deny("forbidden_scope")

    if parsed[0] == "dm" and parsed[1] == ctx.platform and parsed[2] == ctx.sender_id:
        return _allow_write(TrustTier.member, decay, "allowed_dm")
    return _deny("forbidden_scope")


class IMScopePolicy:
    """Four-quadrant IM scope isolation and write-authority policy."""

    def read_filter(self, ctx: IMAccessContext) -> ScopeFilter:
        ctx = _require_ctx(ctx)
        if ctx.persona_id is None:
            raise ValidationError("read_filter requires non-null persona_id")
        channel_kind, scope = _channel_scope(ctx)
        persona_scope = _build_scope("persona", ctx.persona_id)
        return ScopeFilter(
            tenant_id=ctx.tenant_id,
            exact_scopes=(persona_scope, scope),
            scope_prefixes=(f"{scope}:user:",) if channel_kind == "group" else (),
        )

    def extraction_filter(self, ctx: IMAccessContext) -> ScopeFilter:
        ctx = _require_ctx(ctx)
        if ctx.sender_trust_tier <= TrustTier.untrusted:
            raise ValidationError("Extraction forbids untrusted context")
        channel_kind, scope = _channel_scope(ctx)
        return ScopeFilter(
            tenant_id=ctx.tenant_id,
            exact_scopes=(scope,),
            scope_prefixes=(f"{scope}:user:",) if channel_kind == "group" else (),
        )

    def purge_filter(self, tenant_id: str, scope_id: str) -> ScopeFilter:
        validate_tenant_id(tenant_id)
        parsed = _parse_im_scope(scope_id)
        if parsed[0] in ("persona", "dm"):
            return ScopeFilter(
                tenant_id=tenant_id,
                exact_scopes=(scope_id,),
                scope_prefixes=(),
            )
        if parsed[0] == "group":
            return ScopeFilter(
                tenant_id=tenant_id,
                exact_scopes=(scope_id,),
                scope_prefixes=(f"{scope_id}:user:",),
            )
        raise ValidationError(
            "Cannot purge a group :user: sub-scope independently of its group source boundary"
        )

    def persona_scope(self, persona_id: str) -> str:
        """Build the canonical persona scope_id for a validated persona identifier."""
        return _build_scope("persona", validate_persona_id(persona_id))

    def channel_scope(self, ctx: IMAccessContext) -> str:
        return _channel_scope(_require_ctx(ctx))[1]

    def write_scope(
        self,
        ctx: IMAccessContext,
        visibility: Literal["self", "shared"],
    ) -> str:
        ctx = _require_ctx(ctx)
        channel_kind, scope = _channel_scope(ctx)
        if visibility == "self":
            if channel_kind == "group":
                return validate_scope_id(f"{scope}:user:{encode_scope_segment(ctx.sender_id)}")
            return scope
        if visibility == "shared":
            if channel_kind == "group":
                return scope
            raise ValidationError("visibility='shared' is forbidden in dm channel")
        raise ValidationError(f"Unknown visibility value: {visibility!r}")

    def context_from_source(self, source: SourceEvent) -> IMAccessContext:
        source = _require_source(source)
        if source.role != "user":
            raise ValidationError("Extraction requires role=='user'")
        if source.sender_trust_tier <= TrustTier.untrusted:
            raise ValidationError("Extraction forbids untrusted source")
        parsed = _parse_im_scope(source.scope_id)
        if parsed[0] == "group":
            return IMAccessContext(
                tenant_id=source.tenant_id,
                channel_kind="group",
                platform=parsed[1],
                persona_id=None,
                group_id=parsed[2],
                sender_id=source.sender_id,
                sender_trust_tier=source.sender_trust_tier,
            )
        if parsed[0] == "dm":
            if parsed[2] != source.sender_id:
                raise ValidationError("DM source scope_id sender does not match source.sender_id")
            return IMAccessContext(
                tenant_id=source.tenant_id,
                channel_kind="dm",
                platform=parsed[1],
                persona_id=None,
                group_id=None,
                sender_id=source.sender_id,
                sender_trust_tier=source.sender_trust_tier,
            )
        raise ValidationError(
            f"Extraction requires a channel scope (group or dm), got {source.scope_id!r}"
        )

    def authorize_write(
        self,
        ctx: IMAccessContext,
        scope_id: str,
        kind: ArtifactKind,
    ) -> WriteDecision:
        ctx = _require_ctx(ctx)
        if not isinstance(scope_id, str):
            raise ValidationError(f"scope_id must be a str, got {type(scope_id).__name__}")
        try:
            validated_kind = ArtifactKind(kind)
        except ValueError as exc:
            raise ValidationError(f"Invalid artifact kind: {kind!r}") from exc
        try:
            parsed = _parse_im_scope(scope_id)
        except ValidationError:
            return _deny("invalid_scope")
        return _authorize_write_parsed(ctx, parsed, validated_kind)

    def authorize_mutation(
        self,
        ctx: IMAccessContext,
        target: ArtifactMutationTarget,
        action: MutationAction,
        new_kind: ArtifactKind | None = None,
    ) -> WriteDecision:
        ctx = _require_ctx(ctx)
        target = _require_target(target)
        try:
            mut_action = MutationAction(action)
        except ValueError as exc:
            raise ValidationError(f"Invalid mutation action: {action!r}") from exc

        effective_kind = target.kind
        if mut_action == MutationAction.retire:
            if new_kind is not None:
                raise ValidationError("new_kind is forbidden for retire action")
        elif new_kind is not None:
            try:
                effective_kind = ArtifactKind(new_kind)
            except ValueError as exc:
                raise ValidationError(f"Invalid artifact kind: {new_kind!r}") from exc

        if ctx.tenant_id != target.tenant_id:
            return _deny("cross_tenant")
        if ctx.sender_trust_tier == TrustTier.untrusted:
            return _deny("untrusted_tier")
        if ctx.sender_trust_tier < target.trust_tier:
            return _deny("insufficient_trust_tier")

        try:
            parsed = _parse_im_scope(target.scope_id)
        except ValidationError:
            return _deny("invalid_scope")

        if mut_action == MutationAction.supersede:
            write_decision = _authorize_write_parsed(ctx, parsed, effective_kind)
            if not write_decision.allowed:
                return write_decision

            if (
                ctx.channel_kind == "group"
                and parsed[0] == "group"
                and ctx.sender_trust_tier == TrustTier.member
            ):
                if target.kind != ArtifactKind.fact:
                    return _deny("constraint_requires_scope_admin")
                if target.origin_sender_ids != (ctx.sender_id,):
                    return _deny("not_sole_author")

            # Anti-lockout: system editing non-system group artifacts caps tier at scope_admin
            if (
                ctx.channel_kind == "system"
                and parsed[0] == "group"
                and target.trust_tier != TrustTier.system
            ):
                return write_decision.model_copy(
                    update={
                        "effective_trust_tier": TrustTier.scope_admin,
                        "reason": "allowed_system_supersede_group",
                    }
                )

            return write_decision.model_copy(update={"reason": "allowed_supersede"})

        if ctx.channel_kind == "system":
            return _allow_retire("allowed_system_retire")

        if ctx.channel_kind == "dm":
            if parsed[0] == "dm" and parsed[1] == ctx.platform and parsed[2] == ctx.sender_id:
                return _allow_retire("allowed_dm_retire")
            return _deny("forbidden_scope")

        if parsed[0] == "group_user":
            if parsed[1] != ctx.platform or parsed[2] != ctx.group_id:
                return _deny("forbidden_scope")
            if parsed[3] == ctx.sender_id:
                return _allow_retire("allowed_group_user_self_retire")
            if (
                ctx.sender_trust_tier == TrustTier.scope_admin
                and target.trust_tier == TrustTier.member
            ):
                return _allow_retire("allowed_admin_retire_member_user_scope")
            return _deny("forbidden_other_user_scope")

        if parsed[0] != "group" or parsed[1] != ctx.platform or parsed[2] != ctx.group_id:
            return _deny("forbidden_scope")

        if ctx.sender_trust_tier == TrustTier.scope_admin:
            return _allow_retire("allowed_admin_group_retire")
        if target.kind != ArtifactKind.fact:
            return _deny("constraint_requires_scope_admin")
        if target.origin_sender_ids == (ctx.sender_id,):
            return _allow_retire("allowed_member_group_retire")
        return _deny("not_sole_author")
