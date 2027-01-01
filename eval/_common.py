# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Shared low-level text, UTF-8, strict JSON, and timestamp helpers for eval/."""

from __future__ import annotations

import json
import unicodedata
from datetime import UTC, datetime
from typing import Any

_STRIP_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})
_MAX_MODEL_ID_BYTES = 256


def utc_now_iso() -> str:
    """Return current UTC wall-clock timestamp formatted with trailing Z."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def is_cjk_char(ch: str) -> bool:
    """Return True when ch falls in CJK Unified, Kana, or Hangul ranges."""
    cp = ord(ch)
    return (
        0x3400 <= cp <= 0x4DBF
        or 0x4E00 <= cp <= 0x9FFF
        or 0x3040 <= cp <= 0x30FF
        or 0xAC00 <= cp <= 0xD7AF
    )


def truncate_utf8_scalar(text: str, max_bytes: int) -> str:
    """Truncate strict UTF-8 text on a Unicode scalar boundary to <= max_bytes."""
    if max_bytes < 0:
        raise ValueError(f"max_bytes must be >= 0, got {max_bytes}")
    encoded = text.encode("utf-8", errors="strict")
    if len(encoded) <= max_bytes:
        return text
    cut = max_bytes
    while cut > 0 and (encoded[cut] & 0xC0) == 0x80:
        cut -= 1
    return encoded[:cut].decode("utf-8", errors="strict")


def split_utf8_chunks(text: str, max_bytes: int) -> list[str]:
    """Split strict UTF-8 text on scalar boundaries into chunks <= max_bytes."""
    if max_bytes < 4:
        raise ValueError(f"max_bytes must be >= 4 to fit any UTF-8 scalar, got {max_bytes}")
    encoded = text.encode("utf-8", errors="strict")
    if not encoded:
        return []
    if len(encoded) <= max_bytes:
        return [text]

    chunks: list[str] = []
    pos = 0
    total = len(encoded)
    while pos < total:
        end = min(pos + max_bytes, total)
        while end > pos and end < total and (encoded[end] & 0xC0) == 0x80:
            end -= 1
        chunks.append(encoded[pos:end].decode("utf-8", errors="strict"))
        pos = end
    return chunks


def _normalize_breaks(text: str, replacement: str) -> str:
    text = text.replace("\r\n", replacement)
    for ch in ("\r", "\u2028", "\u2029"):
        if ch in text:
            text = text.replace(ch, replacement)
    return text


def sanitize_single_line_text(text: str) -> str:
    """Normalize line breaks to spaces and strip Cc/Cf/Zl/Zp characters."""
    normalized = _normalize_breaks(text, " ").replace("\n", " ")
    return "".join(ch for ch in normalized if unicodedata.category(ch) not in _STRIP_CATEGORIES)


def sanitize_multiline_text(text: str) -> str:
    """Normalize line breaks to LF and strip non-LF Cc/Cf/Zl/Zp characters."""
    normalized = _normalize_breaks(text, "\n")
    return "".join(
        ch for ch in normalized if ch == "\n" or unicodedata.category(ch) not in _STRIP_CATEGORIES
    )


def normalize_model_id(model_id: str | None) -> str | None:
    """Sanitize and UTF-8 clamp a model_id to <= 256 bytes, returning None when empty."""
    if model_id is None:
        return None
    cleaned = sanitize_single_line_text(model_id).strip()
    if not cleaned:
        return None
    return truncate_utf8_scalar(cleaned, _MAX_MODEL_ID_BYTES).strip() or None


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-RFC 8259 JSON constant is forbidden: {token!r}")


def _strict_object_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, val in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON object key: {key!r}")
        obj[key] = val
    return obj


def assert_no_surrogates(value: Any) -> None:
    """Reject lone UTF-16 surrogates anywhere inside a parsed JSON structure."""
    stack: list[Any] = [value]
    while stack:
        curr = stack.pop()
        if isinstance(curr, str):
            try:
                curr.encode("utf-8", errors="strict")
            except UnicodeEncodeError as exc:
                raise ValueError("JSON string contains forbidden lone UTF-16 surrogate") from exc
        elif isinstance(curr, dict):
            for k, v in curr.items():
                stack.append(k)
                stack.append(v)
        elif isinstance(curr, list):
            stack.extend(curr)


def parse_strict_json(raw_text: str) -> Any:
    """Parse strict RFC 8259 JSON rejecting NaN/Infinity, duplicate keys, and surrogates."""
    parsed = json.loads(
        raw_text,
        parse_constant=_reject_json_constant,
        object_pairs_hook=_strict_object_pairs_hook,
    )
    assert_no_surrogates(parsed)
    return parsed


def parse_strict_json_object(raw_line: str) -> dict[str, Any]:
    """Parse one strict RFC 8259 JSON object."""
    parsed = parse_strict_json(raw_line)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")
    return parsed


def write_strict_json(payload: Any) -> str:
    """Serialize strict RFC 8259 UTF-8 JSON (rejecting NaN/Infinity)."""
    return json.dumps(payload, allow_nan=False, ensure_ascii=False, indent=2) + "\n"
