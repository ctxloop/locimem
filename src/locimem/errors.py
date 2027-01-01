# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Unified domain exceptions for LociMem."""

from __future__ import annotations

__all__ = [
    "ConflictError",
    "LociMemError",
    "NotFoundError",
    "ProviderError",
    "StorageError",
    "ValidationError",
]


class LociMemError(Exception):
    """Base class for all LociMem domain errors.

    Inherits from Exception rather than BaseException so runtime cancellation
    signals (such as asyncio.CancelledError) always pass through untouched.
    """


class ValidationError(LociMemError, ValueError):
    """Raised on invalid boundary inputs or domain invariant violations."""


class NotFoundError(LociMemError):
    """Raised when a targeted mutation record does not exist in scope."""


class ConflictError(LociMemError):
    """Raised on primary-key collision or lifecycle state conflict."""


class StorageError(LociMemError):
    """Raised on underlying storage or search infrastructure failures."""

    def __init__(
        self,
        message: str = "",
        *,
        retryable: bool,
        reason: str | None = None,
    ) -> None:
        self.retryable = retryable
        self.reason = reason or message or "storage_error"
        super().__init__(message or self.reason)


class ProviderError(LociMemError):
    """Raised on LLM or embedding provider invocation failures."""

    def __init__(
        self,
        message: str = "",
        *,
        retryable: bool,
        reason: str | None = None,
    ) -> None:
        self.retryable = retryable
        self.reason = reason or message or "provider_error"
        super().__init__(message or self.reason)
