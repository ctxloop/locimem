# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Identifier generation, value invariants, and scope encoding."""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import unicodedata
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import quote, unquote

import numpy as np

from locimem.errors import ValidationError

__all__ = [
    "MAX_EMBEDDING_FINGERPRINT_BYTES",
    "MAX_SOURCE_CONTENT_BYTES",
    "MAX_SUMMARY_BYTES",
    "MAX_TITLE_BYTES",
    "RESERVED_FAMILIES",
    "VECTOR_L2_NORM_TOLERANCE",
    "decode_scope_segment",
    "encode_scope_segment",
    "format_artifact_ref",
    "format_source_ref",
    "generate_uuidv7",
    "pack_embedding_vector",
    "parse_ref",
    "validate_embedding_fingerprint",
    "validate_embedding_vector",
    "validate_family",
    "validate_group_id",
    "validate_persona_id",
    "validate_platform",
    "validate_scope_id",
    "validate_scope_prefix",
    "validate_sender_id",
    "validate_strict_json_object",
    "validate_summary",
    "validate_tenant_id",
    "validate_title",
    "validate_trimmed_str",
    "validate_utc_datetime",
    "validate_utf8_str",
    "validate_uuidv7",
]

MAX_EMBEDDING_FINGERPRINT_BYTES = 256
MAX_SOURCE_CONTENT_BYTES = 16384
MAX_TITLE_BYTES = 256
MAX_SUMMARY_BYTES = 4096
VECTOR_L2_NORM_TOLERANCE = 1e-3
RESERVED_FAMILIES: frozenset[str] = frozenset({"source", "all"})

_UUIDV7_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z")
_PLATFORM_RE = re.compile(r"^[a-z][a-z0-9_-]*\Z")
_FAMILY_RE = re.compile(r"^[a-z][a-z0-9_]*\Z")
_MAX_UUIDV7_MS = (1 << 48) - 1
_MAX_UUIDV7_COUNTER = (1 << 42) - 1

_uuid_lock = threading.Lock()
_last_uuid_ms = -1
_last_uuid_counter = 0


def validate_uuidv7(value: str) -> str:
    """Validate strict RFC 9562 lowercase hyphenated UUIDv7 string."""
    if not isinstance(value, str):
        raise ValidationError(f"UUIDv7 must be a str, got {type(value).__name__}")
    if _UUIDV7_RE.fullmatch(value) is None:
        raise ValidationError(f"Invalid RFC 9562 UUIDv7: {value!r}")
    return value


def generate_uuidv7() -> str:
    """Generate a thread-safe, monotonic RFC 9562 UUIDv7 with a 42-bit counter."""
    global _last_uuid_ms, _last_uuid_counter
    with _uuid_lock:
        now_ms = time.time_ns() // 1_000_000
        if now_ms > _last_uuid_ms:
            ts_ms = now_ms
            # Seed with MSB=0 (41 bits) so >= 2^41 calls fit in one millisecond without carry.
            counter = int.from_bytes(os.urandom(6), "big") & 0x1FFFFFFFFFF
        else:
            ts_ms = _last_uuid_ms
            counter = _last_uuid_counter + 1
            if counter > _MAX_UUIDV7_COUNTER:
                ts_ms += 1
                counter = int.from_bytes(os.urandom(6), "big") & 0x1FFFFFFFFFF
        if ts_ms < 0 or ts_ms > _MAX_UUIDV7_MS:
            raise ValidationError("UUIDv7 timestamp is out of 48-bit range")
        _last_uuid_ms = ts_ms
        _last_uuid_counter = counter

    counter_hi = (counter >> 30) & 0x0FFF
    counter_lo = counter & 0x3FFFFFFF
    rand_tail = int.from_bytes(os.urandom(4), "big")
    uuid_int = (
        (ts_ms << 80)
        | (0x7 << 76)
        | (counter_hi << 64)
        | (0b10 << 62)
        | (counter_lo << 32)
        | rand_tail
    )
    hex_str = f"{uuid_int:032x}"
    return f"{hex_str[0:8]}-{hex_str[8:12]}-{hex_str[12:16]}-{hex_str[16:20]}-{hex_str[20:32]}"


def validate_utf8_str(value: str, *, field_name: str = "value") -> str:
    """Validate that value is encodable as strict UTF-8 (no surrogates)."""
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be a str, got {type(value).__name__}")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise ValidationError(f"{field_name} contains invalid UTF-8 surrogate") from exc
    return value


def validate_utc_datetime(value: datetime) -> datetime:
    """Validate timezone-aware datetime and normalize it to UTC."""
    if not isinstance(value, datetime):
        raise ValidationError(f"Datetime must be a datetime instance, got {type(value).__name__}")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValidationError("Naive datetime without timezone offset is forbidden")
    return value.astimezone(UTC)


def validate_strict_json_object(value: dict[str, Any]) -> dict[str, Any]:
    """Validate that value serializes as strict RFC 8259 UTF-8 JSON (no NaN/Inf/surrogates)."""
    if not isinstance(value, dict):
        raise ValidationError(f"Strict JSON object must be a dict, got {type(value).__name__}")
    try:
        json.dumps(value, allow_nan=False, ensure_ascii=False).encode("utf-8", errors="strict")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ValidationError(f"Invalid strict UTF-8 JSON object: {exc}") from exc
    return value


def validate_embedding_vector(value: bytes) -> bytes:
    """Validate non-empty little-endian L2-normalized float32 vector bytes."""
    if not isinstance(value, bytes):
        raise ValidationError(f"Embedding vector must be bytes, got {type(value).__name__}")
    if len(value) == 0 or len(value) % 4 != 0:
        raise ValidationError("Embedding vector byte length must be positive and divisible by 4")
    arr = np.frombuffer(value, dtype="<f4")
    if not np.all(np.isfinite(arr)):
        raise ValidationError("Embedding vector must contain only finite float32 values")
    norm = float(np.linalg.norm(arr.astype(np.float64)))
    if not (abs(norm - 1.0) <= VECTOR_L2_NORM_TOLERANCE):
        raise ValidationError(
            f"Embedding vector must be L2-normalized within {VECTOR_L2_NORM_TOLERANCE} "
            f"(got norm={norm})"
        )
    return value


def pack_embedding_vector(values: Sequence[float]) -> bytes:
    """L2-normalize a numeric sequence and pack it into little-endian float32 bytes."""
    if isinstance(values, (str, bytes, bytearray, memoryview)) or not isinstance(values, Sequence):
        raise ValidationError(
            f"Embedding values must be a non-empty numeric sequence, got {type(values).__name__}"
        )
    if len(values) == 0:
        raise ValidationError("Embedding values must be non-empty")
    for item in values:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValidationError(
                f"Embedding vector elements must be int or float, got {type(item).__name__}"
            )
    arr = np.asarray(values, dtype=np.float64)
    if not np.all(np.isfinite(arr)):
        raise ValidationError("Embedding values must be finite numbers")
    norm = float(np.linalg.norm(arr))
    if not math.isfinite(norm) or norm <= 0.0:
        raise ValidationError("Embedding vector must have positive finite L2 norm")
    arr_f32 = (arr / norm).astype("<f4")
    norm_f32 = float(np.linalg.norm(arr_f32.astype(np.float64)))
    if norm_f32 > 0.0:
        arr_f32 = (arr_f32.astype(np.float64) / norm_f32).astype("<f4")
    return validate_embedding_vector(arr_f32.tobytes())


def validate_trimmed_str(
    value: str,
    *,
    max_bytes: int | None = None,
    field_name: str = "value",
) -> str:
    """Validate non-empty trimmed string without surrounding whitespace or Cc/Cf."""
    validate_utf8_str(value, field_name=field_name)
    if not value or value != value.strip():
        raise ValidationError(f"{field_name} must be non-empty without surrounding whitespace")
    if max_bytes is not None and len(value.encode("utf-8")) > max_bytes:
        raise ValidationError(f"{field_name} exceeds maximum UTF-8 byte length {max_bytes}")
    if any(unicodedata.category(ch) in ("Cc", "Cf") for ch in value):
        raise ValidationError(f"{field_name} contains forbidden control or format character")
    return value


def validate_embedding_fingerprint(value: str) -> str:
    """Validate non-empty embedding fingerprint within the 256-byte UTF-8 ABI cap."""
    return validate_trimmed_str(
        value,
        max_bytes=MAX_EMBEDDING_FINGERPRINT_BYTES,
        field_name="embedding_fingerprint",
    )


def validate_tenant_id(value: str) -> str:
    """Validate raw tenant_id identifier."""
    return validate_trimmed_str(value, max_bytes=64, field_name="tenant_id")


def validate_persona_id(value: str) -> str:
    """Validate raw persona_id identifier."""
    return validate_trimmed_str(value, max_bytes=128, field_name="persona_id")


def validate_group_id(value: str) -> str:
    """Validate raw group_id identifier."""
    return validate_trimmed_str(value, max_bytes=128, field_name="group_id")


def validate_sender_id(value: str) -> str:
    """Validate raw sender_id identifier."""
    return validate_trimmed_str(value, max_bytes=128, field_name="sender_id")


def validate_platform(value: str) -> str:
    """Validate platform identifier against charset, regex, and UTF-8 byte cap."""
    validate_trimmed_str(value, max_bytes=32, field_name="platform")
    if _PLATFORM_RE.fullmatch(value) is None:
        raise ValidationError(f"Invalid platform identifier: {value!r}")
    return value


def validate_family(value: str) -> str:
    """Validate concrete artifact family name (rejecting reserved names)."""
    validate_trimmed_str(value, max_bytes=64, field_name="family")
    if _FAMILY_RE.fullmatch(value) is None:
        raise ValidationError(f"Invalid family identifier: {value!r}")
    if value in RESERVED_FAMILIES:
        raise ValidationError(f"Family {value!r} is reserved")
    return value


def encode_scope_segment(raw: str) -> str:
    """Encode non-empty UTF-8 string using uppercase RFC 3986 percent-encoding."""
    validate_utf8_str(raw, field_name="scope segment")
    if not raw:
        raise ValidationError("Scope segment must be non-empty")
    return quote(raw, safe="-._~", encoding="utf-8", errors="strict")


def decode_scope_segment(segment: str) -> str:
    """Strictly decode canonical uppercase RFC 3986 scope segment with round-trip check."""
    if not isinstance(segment, str):
        raise ValidationError(f"Scope segment must be a str, got {type(segment).__name__}")
    if not segment:
        raise ValidationError("Scope segment must be non-empty")
    try:
        decoded = unquote(segment, encoding="utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValidationError(f"Invalid UTF-8 bytes in scope segment: {segment!r}") from exc
    if not decoded or encode_scope_segment(decoded) != segment:
        raise ValidationError(f"Non-canonical percent-encoding in scope segment: {segment!r}")
    return decoded


def _split_scope_id(value: str) -> tuple[list[str], list[str]]:
    """Validate canonical scope_id and return (encoded_parts, decoded_parts) in one pass."""
    validate_utf8_str(value, field_name="scope_id")
    if not value:
        raise ValidationError("scope_id must be non-empty")
    if len(value.encode("utf-8")) > 512:
        raise ValidationError("scope_id exceeds maximum UTF-8 byte length 512")
    if value.startswith(":") or value.endswith(":"):
        raise ValidationError(f"scope_id must not start or end with ':': {value!r}")
    parts = value.split(":")
    decoded = [decode_scope_segment(segment) for segment in parts]
    return parts, decoded


def validate_scope_id(value: str) -> str:
    """Validate canonical scope_id = segment *(':' segment)."""
    _split_scope_id(value)
    return value


def validate_scope_prefix(value: str) -> str:
    """Validate canonical scope_prefix = segment *(':' segment) ':'."""
    validate_utf8_str(value, field_name="scope_prefix")
    if not value or not value.endswith(":") or len(value) == 1:
        raise ValidationError(f"scope_prefix must end with a single ':': {value!r}")
    if len(value.encode("utf-8")) > 512:
        raise ValidationError("scope_prefix exceeds maximum UTF-8 byte length 512")
    validate_scope_id(value[:-1])
    return value


def format_artifact_ref(family: str, artifact_id: str) -> str:
    """Format canonical FAMILY/ID reference."""
    validate_family(family)
    validate_uuidv7(artifact_id)
    return f"{family}/{artifact_id}"


def format_source_ref(source_id: str) -> str:
    """Format canonical source/{source_id} reference."""
    validate_uuidv7(source_id)
    return f"source/{source_id}"


def parse_ref(ref: str) -> tuple[Literal["artifact", "source"], str | None, str]:
    """Parse canonical FAMILY/ID or source/{source_id} reference."""
    if not isinstance(ref, str):
        raise ValidationError(f"Reference must be a str, got {type(ref).__name__}")
    if ref.count("/") != 1:
        raise ValidationError(f"Invalid reference format: {ref!r}")
    prefix, id_part = ref.split("/", 1)
    validate_uuidv7(id_part)
    if prefix == "source":
        return ("source", None, id_part)
    validate_family(prefix)
    return ("artifact", prefix, id_part)


def validate_title(value: str) -> str:
    """Validate pre-sanitized non-empty title without breaks or Cc/Cf."""
    validate_utf8_str(value, field_name="title")
    if not value.strip():
        raise ValidationError("title must be non-empty after trimming whitespace")
    if len(value.encode("utf-8")) > MAX_TITLE_BYTES:
        raise ValidationError(f"title exceeds maximum UTF-8 byte length {MAX_TITLE_BYTES}")
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") for ch in value):
        raise ValidationError("title contains forbidden line break or Cc/Cf character")
    return value


def validate_summary(value: str) -> str:
    """Validate pre-sanitized non-empty summary allowing only LF breaks."""
    validate_utf8_str(value, field_name="summary")
    if not value.strip():
        raise ValidationError("summary must be non-empty after trimming whitespace")
    if len(value.encode("utf-8")) > MAX_SUMMARY_BYTES:
        raise ValidationError(f"summary exceeds maximum UTF-8 byte length {MAX_SUMMARY_BYTES}")
    if any(ch != "\n" and unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") for ch in value):
        raise ValidationError("summary contains forbidden line break or Cc/Cf character")
    return value
