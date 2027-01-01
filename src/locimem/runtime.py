# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Default zero-dependency runtime components: CJK TokenCounter and monotonic UTC Clock."""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime

from locimem.identifiers import validate_utc_datetime, validate_utf8_str

__all__ = [
    "CJKTokenCounter",
    "MonotonicUTCClock",
]


def _is_cjk_scalar(codepoint: int) -> bool:
    return (
        0x3000 <= codepoint <= 0x30FF
        or 0x3400 <= codepoint <= 0x4DBF
        or 0x4E00 <= codepoint <= 0x9FFF
        or 0xAC00 <= codepoint <= 0xD7AF
        or 0xFF00 <= codepoint <= 0xFFEF
    )


class CJKTokenCounter:
    """Built-in zero-dependency CJK-aware token estimator.

    Uses exact integer form of ``ceil(non_cjk_chars / 4.0 + cjk_chars * 1.5)``
    across the 7 closed CJK/Kana/Hangul/Fullwidth Unicode ranges.
    """

    def count(self, text: str) -> int:
        validate_utf8_str(text, field_name="text")
        if not text:
            return 0
        cjk_chars = sum(_is_cjk_scalar(ord(ch)) for ch in text)
        return (len(text) + 5 * cjk_chars + 3) // 4


class MonotonicUTCClock:
    """Thread-safe in-process monotonically non-decreasing UTC clock."""

    def __init__(self, wall_clock: Callable[[], datetime] | None = None) -> None:
        self._wall_clock = wall_clock if wall_clock is not None else (lambda: datetime.now(UTC))
        self._lock = threading.Lock()
        self._last: datetime | None = None

    def now(self) -> datetime:
        current = validate_utc_datetime(self._wall_clock())
        with self._lock:
            if self._last is not None and current < self._last:
                return self._last
            self._last = current
            return current
