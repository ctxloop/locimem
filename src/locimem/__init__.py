# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Public host-facing exports for LociMem."""

import logging

from locimem.engine import (
    CostEntry,
    EngineConfig,
    EngineObserver,
    ExtractionResult,
    LociMemEngine,
    RecallTrace,
    ToolCallResult,
    ToolDefinition,
    TurnToolState,
)
from locimem.errors import (
    ConflictError,
    LociMemError,
    NotFoundError,
    ProviderError,
    StorageError,
    ValidationError,
)
from locimem.identifiers import pack_embedding_vector
from locimem.models import (
    Artifact,
    ArtifactKind,
    ArtifactStatus,
    DecayPolicy,
    EmbeddingResponse,
    EvidenceRecord,
    IMAccessContext,
    ProcessedState,
    RecallPayload,
    SearchHit,
    SourceEvent,
    StructuredLLMResponse,
    TokenUsage,
    TrustTier,
)
from locimem.policy import IMScopePolicy
from locimem.protocols import (
    Clock,
    EmbeddingClient,
    LLMClient,
    TokenCounter,
)

__all__ = [
    "Artifact",
    "ArtifactKind",
    "ArtifactStatus",
    "Clock",
    "ConflictError",
    "CostEntry",
    "DecayPolicy",
    "EmbeddingClient",
    "EmbeddingResponse",
    "EngineConfig",
    "EngineObserver",
    "EvidenceRecord",
    "ExtractionResult",
    "IMAccessContext",
    "IMScopePolicy",
    "LLMClient",
    "LociMemEngine",
    "LociMemError",
    "NotFoundError",
    "ProcessedState",
    "ProviderError",
    "RecallPayload",
    "RecallTrace",
    "SearchHit",
    "SourceEvent",
    "StorageError",
    "StructuredLLMResponse",
    "TokenCounter",
    "TokenUsage",
    "ToolCallResult",
    "ToolDefinition",
    "TrustTier",
    "TurnToolState",
    "ValidationError",
    "pack_embedding_vector",
]

logging.getLogger("locimem").addHandler(logging.NullHandler())
