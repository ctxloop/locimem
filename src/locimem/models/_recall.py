# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Hybrid search and online recall payload boundary models."""

from __future__ import annotations

from itertools import pairwise
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Field, Strict, StrictBool, StrictStr, model_validator

from locimem.errors import ValidationError
from locimem.identifiers import validate_utf8_str
from locimem.models._base import (
    ArtifactKind,
    FamilyStr,
    FiniteFloat,
    NonNegativeFloat,
    NonNegativeInt,
    OriginSenderIds,
    PositiveInt,
    ScopeIdStr,
    SummaryStr,
    TitleStr,
    TrimmedStr,
    UtcDateTime,
    Utf8Str,
    UuidV7Str,
    _LociMemModel,
    _TrustedTier,
    _validate_record_identity,
)
from locimem.models._core import EmbeddingPayload
from locimem.models._policy import ScopeFilter


def _validate_non_empty_text(value: str) -> str:
    validate_utf8_str(value, field_name="text")
    if not value.strip():
        raise ValidationError("Text value must be non-empty after trimming whitespace")
    return value


def _validate_hits_order(
    hits: list[SearchHit],
    *,
    field_name: str,
) -> None:
    """Enforce unique refs and deterministic (-score, ref UTF-8) ordering."""
    seen_refs: set[str] = set()
    for hit in hits:
        if hit.ref in seen_refs:
            raise ValidationError(f"{field_name} contains duplicate ref: {hit.ref!r}")
        seen_refs.add(hit.ref)
    # Python str codepoint order matches UTF-8 byte order (SQLite COLLATE BINARY)
    for prev, curr in pairwise(hits):
        if (-curr.score, curr.ref) < (-prev.score, prev.ref):
            raise ValidationError(f"{field_name} must be ordered by score DESC, then ref UTF-8 ASC")


class SearchRequest(_LociMemModel):
    """Coarse-grained hybrid search request for SearchIndex.search."""

    scope_filter: ScopeFilter
    now: UtcDateTime
    query: Utf8Str
    query_embedding: EmbeddingPayload | None = None
    families: Annotated[tuple[FamilyStr, ...], Field(min_length=1)] | None = None
    limit: PositiveInt
    include_sources: StrictBool
    max_per_sender: PositiveInt | None = None


class SearchHit(_LociMemModel):
    """Single ranked hit returned by SearchIndex.search."""

    record_type: Literal["artifact", "source"]
    ref: StrictStr
    scope_id: ScopeIdStr
    family: FamilyStr | None = None
    artifact_kind: ArtifactKind | None = None
    origin_sender_ids: OriginSenderIds
    trust_tier: _TrustedTier
    title: TitleStr
    summary: SummaryStr
    score: FiniteFloat
    score_breakdown: Annotated[dict[TrimmedStr, FiniteFloat], Strict()] = Field(
        default_factory=dict
    )
    valid_from: UtcDateTime | None = None
    created_at: UtcDateTime

    @model_validator(mode="after")
    def _validate_invariants(self) -> Self:
        _validate_record_identity(self)
        return self


class SearchResponse(_LociMemModel):
    """Deterministic response returned by SearchIndex.search."""

    hits: list[SearchHit] = Field(default_factory=list)
    total_candidates: NonNegativeInt = 0
    capped_hits: NonNegativeInt = 0
    latencies_ms: Annotated[dict[TrimmedStr, NonNegativeFloat], Strict()] = Field(
        default_factory=dict
    )

    @model_validator(mode="after")
    def _validate_invariants(self) -> Self:
        _validate_hits_order(self.hits, field_name="SearchResponse.hits")
        # limit may truncate hits after capping, so total_candidates >= len(hits) + capped_hits
        if self.total_candidates < len(self.hits) + self.capped_hits:
            raise ValidationError("total_candidates must be >= len(hits) + capped_hits")
        return self


class RecallPayload(_LociMemModel):
    """Cache-friendly temporary-channel recall payload."""

    hits: list[SearchHit] = Field(default_factory=list)
    context: Utf8Str
    abstention_hint: Annotated[StrictStr, AfterValidator(_validate_non_empty_text)] | None = None
    trace_id: UuidV7Str

    @property
    def abstained(self) -> bool:
        """Read-only flag indicating whether recall triggered abstention."""
        return self.abstention_hint is not None

    @property
    def source_fallback_used(self) -> bool:
        """Read-only flag indicating whether any recalled hit is a raw source fallback."""
        return any(hit.record_type == "source" for hit in self.hits)

    @model_validator(mode="after")
    def _validate_invariants(self) -> Self:
        _validate_hits_order(self.hits, field_name="RecallPayload.hits")
        has_content = bool(self.hits) or self.abstention_hint is not None
        if has_content and not self.context.strip():
            raise ValidationError(
                "context must be non-empty when hits or abstention_hint is present"
            )
        if not has_content and self.context != "":
            raise ValidationError("context must be empty when hits and abstention_hint are absent")
        return self
