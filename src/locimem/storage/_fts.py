# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Zero-dictionary deterministic CJK + ASCII pre-tokenizer for SQLite FTS5."""

from __future__ import annotations

import unicodedata

_MAX_QUERY_TOKENS: int = 64

_KIND_SEP = 0
_KIND_WORD = 1
_KIND_CJK = 2


def _is_cjk_codepoint(cp: int) -> bool:
    return (
        0x3400 <= cp <= 0x4DBF
        or 0x4E00 <= cp <= 0x9FFF
        or 0xF900 <= cp <= 0xFAFF
        or 0x20000 <= cp <= 0x2A6DF
        or 0x3040 <= cp <= 0x309F
        or 0x30A0 <= cp <= 0x30FF
        or 0xAC00 <= cp <= 0xD7AF
    )


def _fold_and_classify(ch: str) -> tuple[int, str]:
    """Fold fullwidth ASCII + 1-to-1 Simple Lowercase and classify into WORD/CJK/SEP."""
    cp = ord(ch)

    # Fullwidth ASCII digits and letters -> lowercase ASCII
    if 0xFF10 <= cp <= 0xFF19:
        return (_KIND_WORD, chr(cp - 0xFF10 + 0x30))
    if 0xFF21 <= cp <= 0xFF3A:
        return (_KIND_WORD, chr(cp - 0xFF21 + 0x61))
    if 0xFF41 <= cp <= 0xFF5A:
        return (_KIND_WORD, chr(cp - 0xFF41 + 0x61))

    # Standard ASCII
    if 0x0041 <= cp <= 0x005A:
        return (_KIND_WORD, chr(cp + 0x20))
    if (0x0061 <= cp <= 0x007A) or (0x0030 <= cp <= 0x0039):
        return (_KIND_WORD, ch)
    if cp < 0x0080:
        return (_KIND_SEP, "")

    # Explicit CJK closed intervals
    if _is_cjk_codepoint(cp):
        return (_KIND_CJK, ch)

    # Explicitly exclude CJK punctuation/symbols and fullwidth/halfwidth forms
    if (0x3000 <= cp <= 0x303F) or (0xFF00 <= cp <= 0xFFEF):
        return (_KIND_SEP, "")

    # Non-ASCII letters/numbers: 1-to-1 Unicode Simple Lowercase (U+0130 -> 'i')
    if unicodedata.category(ch)[0] in ("L", "N"):
        return (_KIND_WORD, "i" if cp == 0x0130 else ch.lower())

    return (_KIND_SEP, "")


def _iter_runs(text: str) -> list[tuple[int, str]]:
    runs: list[tuple[int, str]] = []
    current_kind = _KIND_SEP
    buf: list[str] = []

    for ch in text:
        kind, mapped = _fold_and_classify(ch)
        if kind != current_kind:
            if buf:
                runs.append((current_kind, "".join(buf)))
                buf.clear()
            current_kind = kind
        if kind != _KIND_SEP:
            buf.append(mapped)

    if buf:
        runs.append((current_kind, "".join(buf)))
    return runs


def _tokenize(text: str, *, include_cjk_unigrams: bool) -> list[str]:
    tokens: list[str] = []
    for kind, run in _iter_runs(text):
        if kind == _KIND_WORD or len(run) == 1:
            tokens.append(run)
        else:
            if include_cjk_unigrams:
                tokens.extend(run)
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


def tokenize_for_index(text: str) -> str:
    """Pre-tokenize text for FTS5 indexing (space-separated WORD + CJK unigram/bigram)."""
    return " ".join(_tokenize(text, include_cjk_unigrams=True))


def build_fts_match_query(query: str) -> str | None:
    """Build a 100% syntax-safe FTS5 MATCH expression, or None if no tokens remain."""
    deduped = list(dict.fromkeys(_tokenize(query, include_cjk_unigrams=False)))[:_MAX_QUERY_TOKENS]
    return " OR ".join(f'"{tok}"' for tok in deduped) if deduped else None
