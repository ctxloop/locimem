# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""MemoryStore request and read-projection boundary models."""

from __future__ import annotations

from itertools import pairwise
from typing import Literal, Self

from pydantic import Field, StrictStr, model_validator

from locimem.errors import ValidationError
from locimem.models._base import (
    ArtifactKind,
    ArtifactStatus,
    FamilyStr,
    OriginSenderIds,
    PositiveFloat,
    ProcessedState,
    ScopeIdStr,
    StrictJsonObject,
    TenantIdStr,
    TrustTier,
    UtcDateTime,
    UuidV7Str,
    _LociMemModel,
    _TrustedTier,
    _validate_record_identity,
)
from locimem.models._core import Artifact, ArtifactLineage, EmbeddingPayload, SourceEvent


class UpdateSourceStateRequest(_LociMemModel):
    """Request to update extraction state for a SourceEvent."""

    tenant_id: TenantIdStr
    scope_id: ScopeIdStr
    source_id: UuidV7Str
    processed_state: ProcessedState


class ExplicitAccessRequest(_LociMemModel):
    """Pure mechanical explicit reinforcement request for record_explicit_access."""

    tenant_id: TenantIdStr
    scope_id: ScopeIdStr
    artifact_id: UuidV7Str
    accessed_at: UtcDateTime
    strength_delta: PositiveFloat
    max_strength: PositiveFloat | None = None


class ArtifactState(_LociMemModel):
    """Read projection combining an Artifact with its immutable attribution."""

    artifact: Artifact
    origin_sender_ids: OriginSenderIds


class ArtifactCommitItem(_LociMemModel):
    """One new artifact commit item inside CommitArtifactsRequest."""

    artifact: Artifact
    lineages: tuple[ArtifactLineage, ...]
    supersedes: tuple[UuidV7Str, ...] = ()
    embedding: EmbeddingPayload | None = None
    source_scope_id: ScopeIdStr | None = None

    @model_validator(mode="after")
    def _validate_invariants(self) -> Self:
        if (
            self.artifact.status != ArtifactStatus.active
            or self.artifact.superseded_by is not None
            or self.artifact.last_accessed_at is not None
        ):
            raise ValidationError("New Artifact does not satisfy initial-state invariants")
        if not self.lineages:
            raise ValidationError("ArtifactCommitItem.lineages must be non-empty")

        seen_source_ids: set[str] = set()
        seen_sourceless_senders: set[str] = set()

        for lineage in self.lineages:
            if lineage.artifact_id != self.artifact.artifact_id:
                raise ValidationError(
                    "Every ArtifactLineage.artifact_id must match artifact.artifact_id"
                )
            if self.artifact.trust_tier > lineage.origin_trust_tier:
                raise ValidationError(
                    "Zero-exception anti-laundering violated: "
                    "artifact.trust_tier exceeds min(lineage.origin_trust_tier)"
                )
            # Mirror SQLite partial unique indexes: sourced by source_id, sourceless by sender
            if lineage.source_id is not None:
                if lineage.source_id in seen_source_ids:
                    raise ValidationError(
                        f"Duplicate lineage source_id in commit item: {lineage.source_id!r}"
                    )
                seen_source_ids.add(lineage.source_id)
            else:
                if lineage.origin_sender_id in seen_sourceless_senders:
                    raise ValidationError(
                        "Duplicate sourceless lineage origin_sender_id in commit item: "
                        f"{lineage.origin_sender_id!r}"
                    )
                seen_sourceless_senders.add(lineage.origin_sender_id)

        seen_supersedes: set[str] = set()
        for target_id in self.supersedes:
            if target_id == self.artifact.artifact_id:
                raise ValidationError("Artifact cannot supersede itself")
            if target_id in seen_supersedes:
                raise ValidationError(f"Duplicate supersede target artifact_id: {target_id!r}")
            seen_supersedes.add(target_id)

        # Storage verifies source.scope_id without IM parsing; fail-closed on sourceless commits
        if seen_source_ids and self.source_scope_id is None:
            raise ValidationError(
                "source_scope_id is required when any lineage references a source_id"
            )
        if not seen_source_ids and self.source_scope_id is not None:
            raise ValidationError(
                "source_scope_id must be None when no lineage references a source_id"
            )
        return self


class CommitArtifactsRequest(_LociMemModel):
    """Single-transaction batch commit request for MemoryStore.commit_artifacts."""

    tenant_id: TenantIdStr
    items: tuple[ArtifactCommitItem, ...]
    mark_sources_processed: tuple[UuidV7Str, ...] = ()

    @model_validator(mode="after")
    def _validate_invariants(self) -> Self:
        if not self.items:
            raise ValidationError("CommitArtifactsRequest.items must be non-empty")

        seen_artifacts: set[str] = set()
        seen_supersedes: set[str] = set()
        fp_byte_lens: dict[str, int] = {}

        for item in self.items:
            if item.artifact.tenant_id != self.tenant_id:
                raise ValidationError(
                    "Every item artifact.tenant_id must match CommitArtifactsRequest.tenant_id"
                )
            if item.artifact.artifact_id in seen_artifacts:
                raise ValidationError(
                    f"Duplicate artifact_id across commit items: {item.artifact.artifact_id!r}"
                )
            seen_artifacts.add(item.artifact.artifact_id)

            for target_id in item.supersedes:
                if target_id in seen_supersedes:
                    raise ValidationError(
                        f"Conflicting supersede target across commit items: {target_id!r}"
                    )
                seen_supersedes.add(target_id)

            if item.embedding is not None:
                fp = item.embedding.embedding_fingerprint
                vec_len = len(item.embedding.vector)
                existing_len = fp_byte_lens.get(fp)
                if existing_len is not None and existing_len != vec_len:
                    raise ValidationError(
                        f"Inconsistent vector byte length for embedding fingerprint {fp!r}: "
                        f"{existing_len} vs {vec_len}"
                    )
                fp_byte_lens[fp] = vec_len

        # supersedes may only target pre-existing artifacts, not items created in this batch
        intra_batch = seen_artifacts & seen_supersedes
        if intra_batch:
            target_id = min(intra_batch)
            raise ValidationError(f"Intra-batch supersede target is not allowed: {target_id!r}")

        seen_mark_sources: set[str] = set()
        for src_id in self.mark_sources_processed:
            if src_id in seen_mark_sources:
                raise ValidationError(f"Duplicate source_id in mark_sources_processed: {src_id!r}")
            seen_mark_sources.add(src_id)
        return self


class EvidenceRecord(_LociMemModel):
    """Lossless pure-data evidence record returned by get_evidence."""

    record_type: Literal["artifact", "source"]
    ref: StrictStr
    scope_id: ScopeIdStr
    family: FamilyStr | None = None
    artifact_kind: ArtifactKind | None = None
    trust_tier: _TrustedTier
    origin_sender_ids: OriginSenderIds
    status: ArtifactStatus | None = None
    valid_from: UtcDateTime | None = None
    superseded_by: UuidV7Str | None = None
    created_at: UtcDateTime
    detail: StrictJsonObject | None = None
    sources: list[SourceEvent] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_invariants(self) -> Self:
        parsed_id = _validate_record_identity(self)

        if self.record_type == "artifact":
            if self.status is None or self.detail is None:
                raise ValidationError("Artifact evidence requires non-null status and detail")
            if self.status == ArtifactStatus.retired and self.superseded_by is not None:
                raise ValidationError("Retired artifact evidence must have superseded_by=None")
            if self.superseded_by == parsed_id:
                raise ValidationError("EvidenceRecord.superseded_by must not equal artifact_id")
            seen_source_ids: set[str] = set()
            for src in self.sources:
                if src.role != "user" or src.sender_trust_tier <= TrustTier.untrusted:
                    raise ValidationError(
                        "EvidenceRecord.sources must include only whitelisted user sources"
                    )
                if src.source_id in seen_source_ids:
                    raise ValidationError(
                        f"EvidenceRecord.sources contains duplicate source_id: {src.source_id!r}"
                    )
                seen_source_ids.add(src.source_id)
            for prev, curr in pairwise(self.sources):
                if (curr.created_at, curr.source_id) <= (prev.created_at, prev.source_id):
                    raise ValidationError(
                        "EvidenceRecord.sources must be deduplicated and sorted by "
                        "(created_at ASC, source_id ASC)"
                    )
        else:
            # record_type == "source": metadata must mirror the single whitelisted user source
            if self.status is not None or self.superseded_by is not None or self.detail is not None:
                raise ValidationError(
                    "Source evidence must have status, superseded_by, and detail as None"
                )
            if len(self.sources) != 1:
                raise ValidationError("Source evidence must contain exactly one source")
            src = self.sources[0]
            if (
                src.source_id != parsed_id
                or src.role != "user"
                or src.scope_id != self.scope_id
                or src.sender_trust_tier != self.trust_tier
                or self.origin_sender_ids != (src.sender_id,)
                or src.created_at != self.created_at
            ):
                raise ValidationError(
                    "Source evidence does not match its whitelisted user SourceEvent"
                )
        return self
