# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Black-box tests for identifiers, value invariants, scope grammar, and sanitization."""

from __future__ import annotations

import struct
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import numpy as np
import pytest

from locimem import StructuredLLMResponse, ValidationError
from locimem.identifiers import (
    decode_scope_segment,
    encode_scope_segment,
    format_artifact_ref,
    format_source_ref,
    generate_uuidv7,
    pack_embedding_vector,
    parse_ref,
    validate_embedding_fingerprint,
    validate_embedding_vector,
    validate_family,
    validate_group_id,
    validate_persona_id,
    validate_platform,
    validate_scope_id,
    validate_scope_prefix,
    validate_sender_id,
    validate_summary,
    validate_tenant_id,
    validate_title,
    validate_utc_datetime,
    validate_uuidv7,
)


def _unit_vec_bytes(values: list[float], *, dtype: str = "<f4") -> bytes:
    return np.asarray(values, dtype=dtype).tobytes()


def test_uuidv7_strict_validation_and_monotonic_generation() -> None:
    valid = "0194f0a2-7b1c-7000-8000-000000000001"
    assert validate_uuidv7(valid) == valid

    for bad in [
        valid.upper(),
        "0194f0a2-7b1c-4000-8000-000000000001",  # v4
        "00000000-0000-0000-0000-000000000000",  # nil
        "0194f0a2-7b1c-7000-7000-000000000001",  # bad variant
        "0194f0a27b1c70008000000000000001",  # missing hyphens
        f"{valid}\n",
        f" {valid}",
    ]:
        with pytest.raises(ValidationError):
            validate_uuidv7(bad)

    generated = [generate_uuidv7() for _ in range(5000)]
    for item in generated:
        validate_uuidv7(item)
    assert generated == sorted(generated)
    assert len(set(generated)) == len(generated)


@pytest.mark.parametrize(
    "raw",
    [
        "!room@user:matrix.org",
        'alice%20bob|[]<>"&,',
        "群聊-测试_1.0~x",
        "a b\tc",
    ],
)
def test_scope_segment_rfc3986_round_trip(raw: str) -> None:
    encoded = encode_scope_segment(raw)
    assert ":" not in encoded
    assert decode_scope_segment(encoded) == raw
    scope_id = f"group:matrix:{encoded}"
    assert validate_scope_id(scope_id) == scope_id
    assert validate_scope_prefix(f"{scope_id}:user:") == f"{scope_id}:user:"


@pytest.mark.parametrize(
    "bad_segment",
    [
        "",
        "abc%2fdef",  # lowercase hex
        "%7E",  # over-encoded unreserved '~'
        "%FF",  # invalid UTF-8
        "%ED%A0%80",  # surrogate UTF-8
        "abc%2",  # truncated/invalid percent escape
        "a:b",  # unencoded delimiter
        "中文",  # unencoded non-ASCII
    ],
)
def test_decode_scope_segment_rejects_non_canonical_inputs(bad_segment: str) -> None:
    with pytest.raises(ValidationError):
        decode_scope_segment(bad_segment)


def test_scope_id_and_scope_prefix_dual_grammar_isolation() -> None:
    assert validate_scope_id("group:im:100") == "group:im:100"
    assert validate_scope_prefix("group:im:100:user:") == "group:im:100:user:"

    for bad_scope_id in [
        "",
        ":",
        ":group:im:100",
        "group:im:100:",
        "group::100",
        "a" * 513,
    ]:
        with pytest.raises(ValidationError):
            validate_scope_id(bad_scope_id)

    for bad_prefix in ["", ":", "group:im:100", "group:im:100::", "a" * 512 + ":"]:
        with pytest.raises(ValidationError):
            validate_scope_prefix(bad_prefix)


def test_identifier_byte_caps_charsets_and_reserved_families() -> None:
    assert validate_tenant_id("a" * 64)
    with pytest.raises(ValidationError):
        validate_tenant_id("中" * 22)  # 66 UTF-8 bytes > 64

    for fn in (validate_persona_id, validate_group_id, validate_sender_id):
        assert fn("x" * 128)
        with pytest.raises(ValidationError):
            fn("x" * 129)

    assert validate_platform("a" * 32)
    for bad_platform in ["", "A1", "1im", "im.chat", "im\n", "a" * 33]:
        with pytest.raises(ValidationError):
            validate_platform(bad_platform)

    assert validate_family("atomic_memory") == "atomic_memory"
    for bad_family in ["source", "all", "Atomic", "a-b", "atomic\n", "a" * 65]:
        with pytest.raises(ValidationError):
            validate_family(bad_family)

    for bad_raw in ["", "   ", " alice", "alice ", "a\x00b", "a\u202eb"]:
        with pytest.raises(ValidationError):
            validate_sender_id(bad_raw)


def test_embedding_vector_validation_invariants() -> None:
    valid = _unit_vec_bytes([0.6, 0.8])
    assert validate_embedding_vector(valid) == valid
    assert validate_embedding_vector(_unit_vec_bytes([1.0005, 0.0]))  # within 1e-3 tolerance

    for bad in [
        _unit_vec_bytes([1.002, 0.0]),  # outside 1e-3 tolerance
        _unit_vec_bytes([0.0, 0.0]),  # zero vector
        struct.pack("<f", 1e-45),  # subnormal underflow
        _unit_vec_bytes([0.6, 0.8], dtype=">f4"),  # big-endian rejected
        _unit_vec_bytes([float("nan"), 1.0]),
        _unit_vec_bytes([float("inf"), 0.0]),
        b"",
        b"\x00\x00\x00",
    ]:
        with pytest.raises(ValidationError):
            validate_embedding_vector(bad)

    packed = pack_embedding_vector([3.0, 4.0])
    assert validate_embedding_vector(packed) == valid
    for bad_seq in (
        [],
        [0.0, 0.0],
        [True, 1.0],
        [float("nan"), 1.0],
        [float("inf"), 0.0],
        "12",
        b"12",
    ):
        with pytest.raises(ValidationError):
            pack_embedding_vector(bad_seq)  # type: ignore[arg-type]


def test_datetime_and_strict_json_validation() -> None:
    plus_eight = timezone(timedelta(hours=8))
    aware = datetime(2026, 12, 21, 15, 0, 0, 123456, tzinfo=plus_eight)
    normalized = validate_utc_datetime(aware)
    assert normalized.tzinfo == UTC
    assert normalized == datetime(2026, 12, 21, 7, 0, 0, 123456, tzinfo=UTC)

    with pytest.raises(ValidationError):
        validate_utc_datetime(datetime(2026, 12, 21, 15, 0, 0))

    shared: dict[str, Any] = {"x": 1}
    resp = StructuredLLMResponse(
        model_id="m1",
        data={"a": shared, "b": [shared, None, True, 2.5, "ok"]},
    )
    assert resp.data["a"] == {"x": 1}

    cycle: dict[str, Any] = {}
    cycle["self"] = cycle
    for bad_json in [
        {"n": float("nan")},
        {"s": "\ud800"},
        {1: "non_str_key"},
        {"t": (1, 2)},
        {"b": b"bytes"},
        cycle,
        [1, 2, 3],
    ]:
        with pytest.raises(ValidationError):
            StructuredLLMResponse(model_id="m1", data=bad_json)  # type: ignore[arg-type]


def test_ref_helpers_and_text_validation_rules() -> None:
    aid = generate_uuidv7()
    sid = generate_uuidv7()
    assert parse_ref(format_artifact_ref("atomic_memory", aid)) == (
        "artifact",
        "atomic_memory",
        aid,
    )
    assert parse_ref(format_source_ref(sid)) == ("source", None, sid)
    for bad_ref in [f"all/{aid}", f"atomic_memory/{aid}/extra", "invalid", f"source/{aid.upper()}"]:
        with pytest.raises(ValidationError):
            parse_ref(bad_ref)

    assert validate_title("single line title") == "single line title"
    assert validate_summary("rule1\nrule2") == "rule1\nrule2"

    for bad_title in ["", "   ", "a\nb", "a\rb", "a\u2028b", "a\u2029b", "a\u200bb", "a\x00b"]:
        with pytest.raises(ValidationError):
            validate_title(bad_title)
    for bad_summary in ["", "   ", "a\rb", "a\u2028b", "a\u2029b", "a\u200bb", "a\x00b"]:
        with pytest.raises(ValidationError):
            validate_summary(bad_summary)

    assert validate_title("a" * 256)
    with pytest.raises(ValidationError):
        validate_title("a" * 257)
    assert validate_summary("a" * 4096)
    with pytest.raises(ValidationError):
        validate_summary("a" * 4097)
    assert validate_embedding_fingerprint("f" * 256) == "f" * 256
    with pytest.raises(ValidationError):
        validate_embedding_fingerprint("f" * 257)
