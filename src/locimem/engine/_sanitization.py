# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Exit text sanitization, XML wrapping, token budgeting, and salience gating."""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from locimem.engine._models import (
    ABSTENTION_NOTICE,
    UNTRUSTED_EVIDENCE_NOTICE,
    UNTRUSTED_MEMORIES_NOTICE,
)
from locimem.errors import ValidationError
from locimem.identifiers import (
    encode_scope_segment,
    validate_trimmed_str,
    validate_utc_datetime,
    validate_utf8_str,
)
from locimem.models import EvidenceRecord, SearchHit, SourceEvent
from locimem.protocols import TokenCounter
from locimem.runtime import CJKTokenCounter

logger = logging.getLogger(__name__)

_STRIP_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})
_XML_TEXT_TABLE = str.maketrans({"&": "&amp;", "<": "&lt;", ">": "&gt;"})
_XML_ATTR_TABLE = str.maketrans(
    {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&apos;"}
)
_MAX_EVIDENCE_DETAIL_CHARS = 2000
_MAX_EVIDENCE_SOURCE_CHARS = 500
_MAX_EVIDENCE_SOURCES = 5

# Bare @mentions at start or after whitespace/common CJK/ASCII delimiters; preserves emails.
_MENTION_RE = re.compile(r"(?:(?<=^)|(?<=[\s,，、]))@[\w.-]+")


def _normalize_breaks(text: str, replacement: str) -> str:
    text = text.replace("\r\n", replacement)
    for ch in ("\r", "\u2028", "\u2029"):
        if ch in text:
            text = text.replace(ch, replacement)
    return text


def strip_control_and_format(text: str, *, preserve_newline: bool = False) -> str:
    """Strip Cc/Cf/Zl/Zp (including BiDi and zero-width) characters from strict UTF-8 text."""
    validate_utf8_str(text, field_name="text")
    if preserve_newline:
        text = _normalize_breaks(text, "\n")
        return "".join(
            ch for ch in text if ch == "\n" or unicodedata.category(ch) not in _STRIP_CATEGORIES
        )
    return "".join(ch for ch in text if unicodedata.category(ch) not in _STRIP_CATEGORIES)


def sanitize_single_line(text: str) -> str:
    """Collapse line breaks to spaces and strip Cc/Cf/Zl/Zp (BiDi/zero-width) characters."""
    validate_utf8_str(text, field_name="text")
    normalized = _normalize_breaks(text, " ").replace("\n", " ")
    return "".join(ch for ch in normalized if unicodedata.category(ch) not in _STRIP_CATEGORIES)


def sanitize_multiline(text: str) -> str:
    """Normalize line breaks to LF and strip non-LF Cc/Cf/Zl/Zp (BiDi/zero-width) characters."""
    return strip_control_and_format(text, preserve_newline=True)


def sanitize_title(text: str) -> str:
    """Sanitize and trim a single-line title before boundary validation."""
    return sanitize_single_line(text).strip()


def sanitize_summary(text: str) -> str:
    """Sanitize and trim a multi-line summary before boundary validation."""
    return sanitize_multiline(text).strip()


def escape_xml_text(text: str) -> str:
    """Single-pass XML text escaping for &, <, and >."""
    return text.translate(_XML_TEXT_TABLE)


def escape_xml_attr(value: str) -> str:
    """Single-pass XML attribute escaping for &, <, >, ", and '."""
    return value.translate(_XML_ATTR_TABLE)


def encode_senders_attr(sender_ids: Sequence[str]) -> str:
    """Encode sender_ids with uppercase RFC 3986 %XX and join with commas."""
    return ",".join(encode_scope_segment(sender_id) for sender_id in sender_ids)


def format_utc_iso(dt: datetime) -> str:
    """Format timezone-aware datetime as canonical UTC ISO-8601 with trailing Z."""
    return validate_utc_datetime(dt).isoformat().replace("+00:00", "Z")


def parse_aware_iso_datetime(value: str) -> datetime:
    """Strictly parse a timezone-aware ISO-8601 datetime string and normalize to UTC."""
    validate_trimmed_str(value, max_bytes=64, field_name="datetime")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError(f"Invalid ISO-8601 datetime string: {value!r}") from exc
    return validate_utc_datetime(parsed)


def truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    """Truncate strict UTF-8 text on a Unicode scalar boundary to <= max_bytes."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    cut = max_bytes
    while cut > 0 and (encoded[cut] & 0xC0) == 0x80:
        cut -= 1
    return encoded[:cut].decode("utf-8")


def validate_json_depth(value: Any, *, max_depth: int = 16) -> None:
    """Iteratively validate JSON container nesting depth without recursion overflow."""
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if isinstance(current, (dict, list)):
            next_depth = depth + 1
            if next_depth > max_depth:
                raise ValidationError(f"JSON nesting depth exceeds maximum {max_depth}")
            children = current.values() if isinstance(current, dict) else current
            for item in children:
                if isinstance(item, (dict, list)):
                    stack.append((item, next_depth))


class SafeTokenCounter:
    """Contract-enforcing TokenCounter wrapper degrading to CJKTokenCounter on breach/error."""

    __slots__ = ("_counter", "_degraded", "_empty_verified", "_fallback")

    def __init__(self, token_counter: TokenCounter | None = None) -> None:
        self._fallback = CJKTokenCounter()
        self._counter = token_counter
        self._degraded = token_counter is None
        self._empty_verified = False

    def _call_custom(self, text: str) -> int | None:
        if self._counter is None:
            return None
        try:
            result = self._counter.count(text)
        except Exception as exc:
            logger.warning(
                "Custom TokenCounter failed; permanently falling back to CJKTokenCounter "
                "(error_type=%s)",
                type(exc).__name__,
            )
            return None
        if type(result) is not int or result < 0:
            logger.warning(
                "Custom TokenCounter violated contract; permanently falling back to "
                "CJKTokenCounter (reason=invalid_count)"
            )
            return None
        if text == "" and result != 0:
            logger.warning(
                "Custom TokenCounter violated contract; permanently falling back to "
                "CJKTokenCounter (reason=non_zero_empty)"
            )
            return None
        return result

    def count(self, text: str) -> int:
        """Count tokens with strict contract checks and automatic CJK fallback."""
        validate_utf8_str(text, field_name="text")
        if self._degraded or self._counter is None:
            return self._fallback.count(text)

        if not self._empty_verified:
            empty_count = self._call_custom("")
            if empty_count != 0:
                self._degraded = True
                return self._fallback.count(text)
            self._empty_verified = True
            if text == "":
                return 0

        counted = self._call_custom(text)
        if counted is None:
            self._degraded = True
            return self._fallback.count(text)
        return counted


def render_memory_item(hit: SearchHit) -> str:
    """Render one SearchHit into an untrusted <memory_item> element without score fields."""
    attrs: list[str] = [
        f'ref="{escape_xml_attr(hit.ref)}"',
        f'type="{hit.record_type}"',
        f'scope="{escape_xml_attr(hit.scope_id)}"',
    ]
    if hit.record_type == "artifact":
        if hit.artifact_kind is None or hit.valid_from is None:
            raise ValidationError("Artifact SearchHit requires artifact_kind and valid_from")
        attrs.extend(
            (
                f'kind="{hit.artifact_kind.value}"',
                f'tier="{hit.trust_tier.value}"',
                f'senders="{encode_senders_attr(hit.origin_sender_ids)}"',
                f'valid_from="{format_utc_iso(hit.valid_from)}"',
            )
        )
    else:
        attrs.extend(
            (
                f'tier="{hit.trust_tier.value}"',
                f'senders="{encode_senders_attr(hit.origin_sender_ids)}"',
                f'created_at="{format_utc_iso(hit.created_at)}"',
            )
        )

    title_text = escape_xml_text(sanitize_single_line(hit.title))
    summary_text = escape_xml_text(sanitize_multiline(hit.summary))
    return (
        f"<memory_item {' '.join(attrs)}>\n"
        f"<title>{title_text}</title>\n"
        f"<summary>{summary_text}</summary>\n"
        f"</memory_item>"
    )


def render_untrusted_memories_xml(hits: Sequence[SearchHit]) -> str:
    """Wrap all SearchHits in <locimem_untrusted_memories> in (-score, ref) order."""
    if not hits:
        return ""
    ordered = sorted(hits, key=lambda h: (-h.score, h.ref))
    open_tag = f'<locimem_untrusted_memories notice="{escape_xml_attr(UNTRUSTED_MEMORIES_NOTICE)}">'
    items = [render_memory_item(hit) for hit in ordered]
    return f"{open_tag}\n" + "\n".join(items) + "\n</locimem_untrusted_memories>"


def pack_memory_hits(
    hits: Sequence[SearchHit],
    *,
    token_budget: int,
    token_counter: SafeTokenCounter,
) -> tuple[list[SearchHit], str, int]:
    """Pack SearchHits whole-item-by-whole-item within token_budget in (-score, ref) order."""
    if not hits:
        return ([], "", 0)

    ordered = sorted(hits, key=lambda h: (-h.score, h.ref))
    open_tag = f'<locimem_untrusted_memories notice="{escape_xml_attr(UNTRUSTED_MEMORIES_NOTICE)}">'
    close_tag = "</locimem_untrusted_memories>"
    used_tokens = token_counter.count(f"{open_tag}\n\n{close_tag}")

    packed_hits: list[SearchHit] = []
    packed_items: list[str] = []
    budget_skipped = 0

    for hit in ordered:
        item_xml = render_memory_item(hit)
        item_tokens = max(1, token_counter.count(item_xml))
        if used_tokens + item_tokens <= token_budget:
            packed_hits.append(hit)
            packed_items.append(item_xml)
            used_tokens += item_tokens
        else:
            budget_skipped += 1

    if not packed_items:
        return ([], "", budget_skipped)

    memories_xml = f"{open_tag}\n" + "\n".join(packed_items) + f"\n{close_tag}"
    return (packed_hits, memories_xml, budget_skipped)


def render_recall_context(memories_xml: str, *, abstained: bool) -> str:
    """Combine optional untrusted memories XML with out-of-boundary trusted abstention notice."""
    parts: list[str] = []
    if memories_xml:
        parts.append(memories_xml)
    if abstained:
        parts.append(f"<locimem_system_notice>\n{ABSTENTION_NOTICE}\n</locimem_system_notice>")
    return "\n\n".join(parts)


def render_evidence_xml(record: EvidenceRecord) -> str:
    """Render EvidenceRecord with truncate-before-escape anti-injection wrapping."""
    sources_truncated = len(record.sources) > _MAX_EVIDENCE_SOURCES
    attrs: list[str] = [
        f'notice="{escape_xml_attr(UNTRUSTED_EVIDENCE_NOTICE)}"',
        f'ref="{escape_xml_attr(record.ref)}"',
        f'type="{record.record_type}"',
        f'scope="{escape_xml_attr(record.scope_id)}"',
    ]
    if record.artifact_kind is not None:
        attrs.append(f'kind="{record.artifact_kind.value}"')
    attrs.append(f'tier="{record.trust_tier.value}"')
    attrs.append(f'senders="{encode_senders_attr(record.origin_sender_ids)}"')
    if record.status is not None:
        attrs.append(f'status="{record.status.value}"')
    if record.valid_from is not None:
        attrs.append(f'valid_from="{format_utc_iso(record.valid_from)}"')
    if record.superseded_by is not None:
        attrs.append(f'superseded_by="{escape_xml_attr(record.superseded_by)}"')
    attrs.append(f'created_at="{format_utc_iso(record.created_at)}"')
    if sources_truncated:
        attrs.append('sources_truncated="true"')

    lines: list[str] = [f"<locimem_untrusted_evidence {' '.join(attrs)}>"]

    if record.detail:
        compact_json = json.dumps(
            record.detail,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        )
        cleaned_detail = strip_control_and_format(compact_json, preserve_newline=False)
        detail_truncated = len(cleaned_detail) > _MAX_EVIDENCE_DETAIL_CHARS
        truncated_detail = cleaned_detail[:_MAX_EVIDENCE_DETAIL_CHARS]
        escaped_detail = escape_xml_text(truncated_detail)
        if detail_truncated:
            lines.append(f'<detail truncated="true">{escaped_detail}</detail>')
        else:
            lines.append(f"<detail>{escaped_detail}</detail>")

    for source in record.sources[:_MAX_EVIDENCE_SOURCES]:
        cleaned_body = sanitize_multiline(source.content)
        body_truncated = len(cleaned_body) > _MAX_EVIDENCE_SOURCE_CHARS
        truncated_body = cleaned_body[:_MAX_EVIDENCE_SOURCE_CHARS]
        escaped_body = escape_xml_text(truncated_body)
        src_attrs: list[str] = [
            f'source_id="{escape_xml_attr(source.source_id)}"',
            f'scope="{escape_xml_attr(source.scope_id)}"',
            f'sender="{encode_scope_segment(source.sender_id)}"',
            f'tier="{source.sender_trust_tier.value}"',
            f'created_at="{format_utc_iso(source.created_at)}"',
        ]
        if body_truncated:
            src_attrs.append('truncated="true"')
        lines.append(f"<source {' '.join(src_attrs)}>{escaped_body}</source>")

    lines.append("</locimem_untrusted_evidence>")
    return "\n".join(lines)


def render_untrusted_source_xml(source: SourceEvent) -> str:
    """Wrap one SourceEvent in <locimem_untrusted_source> without metadata or display names."""
    attrs = " ".join(
        (
            f'source_id="{escape_xml_attr(source.source_id)}"',
            f'scope="{escape_xml_attr(source.scope_id)}"',
            f'sender="{encode_scope_segment(source.sender_id)}"',
            f'tier="{source.sender_trust_tier.value}"',
            f'created_at="{format_utc_iso(source.created_at)}"',
        )
    )
    escaped_content = escape_xml_text(sanitize_multiline(source.content))
    return f"<locimem_untrusted_source {attrs}>{escaped_content}</locimem_untrusted_source>"


def passes_salience_gate(content: str, *, min_chars: int) -> bool:
    """Return True if content retains effective characters after stripping noise and @mentions."""
    cleaned = sanitize_multiline(content)
    without_mentions = _MENTION_RE.sub("", cleaned)
    effective = "".join(ch for ch in without_mentions if unicodedata.category(ch)[0] in ("L", "N"))
    if not effective:
        return False
    return len(effective) >= min_chars
