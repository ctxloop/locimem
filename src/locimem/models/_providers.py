# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""LLM and embedding provider response and token-metering models."""

from __future__ import annotations

from typing import Annotated, Self

from pydantic import Field, model_validator

from locimem.errors import ValidationError
from locimem.models._base import (
    EmbeddingFingerprintStr,
    EmbeddingVectorBytes,
    NonNegativeInt,
    StrictJsonObject,
    TrimmedStr,
    _LociMemModel,
)


class TokenUsage(_LociMemModel):
    """Provider-reported token usage counts (prompt_tokens includes cached_tokens)."""

    prompt_tokens: NonNegativeInt
    cached_tokens: NonNegativeInt = 0
    completion_tokens: NonNegativeInt = 0

    @model_validator(mode="after")
    def _validate_cached_bound(self) -> Self:
        if self.cached_tokens > self.prompt_tokens:
            raise ValidationError("cached_tokens must be <= prompt_tokens")
        return self


class EmbeddingResponse(_LociMemModel):
    """Batch embedding response returned by EmbeddingClient.embed."""

    model_id: TrimmedStr
    vectors: Annotated[list[EmbeddingVectorBytes], Field(min_length=1)]
    embedding_fingerprint: EmbeddingFingerprintStr
    usage: TokenUsage | None = None

    @model_validator(mode="after")
    def _validate_vectors(self) -> Self:
        if len({len(v) for v in self.vectors}) > 1:
            raise ValidationError(
                "All vectors in EmbeddingResponse must share identical byte length"
            )
        return self


class StructuredLLMResponse(_LociMemModel):
    """Structured generation response returned by LLMClient.generate_structured."""

    model_id: TrimmedStr
    data: StrictJsonObject
    usage: TokenUsage | None = None
