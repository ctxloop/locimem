# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Scope isolation and write-authorization boundary models."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import AfterValidator, StrictBool, StrictStr, model_validator

from locimem.errors import ValidationError
from locimem.identifiers import (
    validate_group_id,
    validate_persona_id,
    validate_platform,
    validate_scope_prefix,
)
from locimem.models._base import (
    ArtifactKind,
    DecayPolicy,
    OriginSenderIds,
    ScopeIdStr,
    SenderIdStr,
    TenantIdStr,
    TrimmedStr,
    TrustTier,
    _LociMemModel,
    _TrustedTier,
)


class IMAccessContext(_LociMemModel):
    """IM session context bound to IMScopePolicy."""

    tenant_id: TenantIdStr = "default"
    channel_kind: Literal["group", "dm", "system"]
    platform: Annotated[StrictStr, AfterValidator(validate_platform)] | None = None
    persona_id: Annotated[StrictStr, AfterValidator(validate_persona_id)] | None = "default"
    group_id: Annotated[StrictStr, AfterValidator(validate_group_id)] | None = None
    sender_id: SenderIdStr
    sender_trust_tier: TrustTier

    @model_validator(mode="after")
    def _validate_invariants(self) -> Self:
        if self.channel_kind == "system":
            if self.sender_trust_tier != TrustTier.system:
                raise ValidationError("system channel requires sender_trust_tier==system")
            if self.group_id is not None:
                raise ValidationError("system channel requires group_id=None")
        elif self.channel_kind == "group":
            if self.sender_trust_tier == TrustTier.system:
                raise ValidationError("group channel forbids sender_trust_tier==system")
            if self.platform is None or self.group_id is None:
                raise ValidationError("group channel requires non-null platform and group_id")
        else:
            if self.sender_trust_tier not in (TrustTier.untrusted, TrustTier.member):
                raise ValidationError("dm channel allows only untrusted or member trust tiers")
            if self.platform is None:
                raise ValidationError("dm channel requires non-null platform")
            if self.group_id is not None:
                raise ValidationError("dm channel requires group_id=None")
        return self


class ScopeFilter(_LociMemModel):
    """Storage-agnostic scope selector carrying exact scopes and literal prefixes."""

    tenant_id: TenantIdStr
    exact_scopes: tuple[ScopeIdStr, ...] = ()
    scope_prefixes: tuple[Annotated[StrictStr, AfterValidator(validate_scope_prefix)], ...] = ()

    @model_validator(mode="after")
    def _validate_non_empty(self) -> Self:
        if not self.exact_scopes and not self.scope_prefixes:
            raise ValidationError(
                "ScopeFilter requires at least one of exact_scopes or scope_prefixes"
            )
        return self


class ArtifactMutationTarget(_LociMemModel):
    """Target artifact metadata passed to ScopePolicy.authorize_mutation."""

    tenant_id: TenantIdStr
    scope_id: ScopeIdStr
    kind: ArtifactKind
    trust_tier: _TrustedTier
    origin_sender_ids: OriginSenderIds


class WriteDecision(_LociMemModel):
    """Authorization decision returned by ScopePolicy write/mutation checks."""

    allowed: StrictBool
    effective_trust_tier: _TrustedTier | None = None
    effective_decay_policy: DecayPolicy | None = None
    reason: TrimmedStr

    @model_validator(mode="after")
    def _validate_invariants(self) -> Self:
        if not self.allowed:
            if self.effective_trust_tier is not None or self.effective_decay_policy is not None:
                raise ValidationError(
                    "Denied WriteDecision must have effective_trust_tier and "
                    "effective_decay_policy set to None"
                )
        # allowed=True: write/supersede must set both; retire creates no artifact so both are None
        elif (self.effective_trust_tier is None) != (self.effective_decay_policy is None):
            raise ValidationError(
                "effective_trust_tier and effective_decay_policy must both be set or both None"
            )
        return self
