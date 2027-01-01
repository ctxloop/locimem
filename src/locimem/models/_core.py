# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Core persisted domain entities: SourceEvent, Artifact, ArtifactLineage, EmbeddingPayload."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Field, StrictStr, model_validator

from locimem.errors import ValidationError
from locimem.identifiers import MAX_SOURCE_CONTENT_BYTES, validate_utf8_str
from locimem.models._base import (
    ArtifactKind,
    ArtifactStatus,
    DecayPolicy,
    EmbeddingFingerprintStr,
    EmbeddingVectorBytes,
    FamilyStr,
    FiniteFloat,
    PositiveFloat,
    ProcessedState,
    ScopeIdStr,
    SenderIdStr,
    StrictJsonObject,
    SummaryStr,
    TenantIdStr,
    TitleStr,
    TrustTier,
    UtcDateTime,
    Utf8Str,
    UuidV7Str,
    _LociMemModel,
    _TrustedTier,
)


def _validate_source_content(value: str) -> str:
    validate_utf8_str(value, field_name="content")
    if not value.strip():
        raise ValidationError("SourceEvent.content must be non-empty after trimming whitespace")
    if len(value.encode("utf-8")) > MAX_SOURCE_CONTENT_BYTES:
        raise ValidationError(
            f"SourceEvent.content exceeds maximum UTF-8 byte length {MAX_SOURCE_CONTENT_BYTES}"
        )
    return value


class SourceEvent(_LociMemModel):
    """Immutable raw chat text input event physically separated from derived memories."""

    source_id: UuidV7Str
    tenant_id: TenantIdStr = "default"
    scope_id: ScopeIdStr
    sender_id: SenderIdStr
    sender_name_snapshot: Utf8Str | None = None
    sender_trust_tier: Literal[TrustTier.untrusted, TrustTier.member, TrustTier.scope_admin]
    role: Literal["user", "assistant"]
    content: Annotated[StrictStr, AfterValidator(_validate_source_content)]
    metadata: StrictJsonObject = Field(default_factory=dict)
    processed_state: ProcessedState = ProcessedState.pending
    created_at: UtcDateTime


class Artifact(_LociMemModel):
    """Flat immutable derived memory entity with bitemporal lifecycle fields."""

    artifact_id: UuidV7Str
    tenant_id: TenantIdStr = "default"
    scope_id: ScopeIdStr
    family: FamilyStr
    kind: ArtifactKind
    title: TitleStr
    summary: SummaryStr
    detail: StrictJsonObject
    valid_from: UtcDateTime
    superseded_by: UuidV7Str | None = None
    confidence: Annotated[FiniteFloat, Field(ge=0.0, le=1.0)]
    strength: PositiveFloat
    last_accessed_at: UtcDateTime | None = None
    status: ArtifactStatus = ArtifactStatus.active
    decay_policy: DecayPolicy
    trust_tier: _TrustedTier
    created_at: UtcDateTime

    @model_validator(mode="after")
    def _validate_invariants(self) -> Self:
        if self.status == ArtifactStatus.retired and self.superseded_by is not None:
            raise ValidationError("Artifact cannot be both retired and superseded")
        if self.superseded_by == self.artifact_id:
            raise ValidationError("superseded_by must not equal artifact_id")
        return self


class ArtifactLineage(_LociMemModel):
    """Four-field public provenance link between an Artifact and its origin/source."""

    artifact_id: UuidV7Str
    source_id: UuidV7Str | None = None
    origin_sender_id: SenderIdStr
    origin_trust_tier: _TrustedTier


class EmbeddingPayload(_LociMemModel):
    """Paired L2-normalized little-endian float32 vector and model fingerprint."""

    vector: EmbeddingVectorBytes
    embedding_fingerprint: EmbeddingFingerprintStr
