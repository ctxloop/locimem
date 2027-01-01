# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Deterministic offline and optional live OpenAI-compatible evaluation providers."""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import math
import os
import random
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html import unescape as html_unescape
from typing import Any

import numpy as np

from eval._common import (
    is_cjk_char,
    normalize_model_id,
    parse_strict_json_object,
    sanitize_multiline_text,
    sanitize_single_line_text,
    truncate_utf8_scalar,
)
from eval.schema import AliasTable, ExtractionHint
from locimem.errors import ProviderError, ValidationError
from locimem.identifiers import (
    MAX_EMBEDDING_FINGERPRINT_BYTES,
    MAX_SUMMARY_BYTES,
    MAX_TITLE_BYTES,
    pack_embedding_vector,
    validate_utc_datetime,
)
from locimem.models import EmbeddingResponse, StructuredLLMResponse, TokenUsage
from locimem.runtime import CJKTokenCounter

DETERMINISTIC_EMBEDDING_DIM = 128
DETERMINISTIC_EMBEDDING_FINGERPRINT = "eval-det-hash-v1-128"
DETERMINISTIC_EMBEDDING_MODEL_ID = "eval-det-embed-v1"
DETERMINISTIC_LLM_MODEL_ID = "eval-det-llm-v1"

LIVE_SECRET_ENV_VARS = (
    "LOCIMEM_EVAL_API_KEY",
    "LOCIMEM_EVAL_EMBED_API_KEY",
    "LOCIMEM_EVAL_API_BASE",
    "LOCIMEM_EVAL_EMBED_API_BASE",
)

_ASCII_WORD_RE = re.compile(r"[a-z0-9]+")
_SOURCE_TAG_RE = re.compile(
    r"<locimem_untrusted_source\s+([^>]*)>(.*?)</locimem_untrusted_source>",
    re.DOTALL,
)
_ATTR_RE = re.compile(r'(\w+)="([^"]*)"')


class ControllableClock:
    """Deterministic monotonically non-decreasing UTC Clock for offline evaluation."""

    def __init__(self, base_at: datetime) -> None:
        self._base_at = validate_utc_datetime(base_at)
        self._current = self._base_at

    def now(self) -> datetime:
        return self._current

    def set_offset(self, offset_s: int) -> datetime:
        target = self._base_at + timedelta(seconds=offset_s)
        if target < self._current:
            raise ValidationError(
                f"Clock offset {offset_s} moves time backwards "
                f"({target.isoformat()} < {self._current.isoformat()})"
            )
        self._current = target
        return self._current


def _hash_text_vector(text: str, dim: int = DETERMINISTIC_EMBEDDING_DIM) -> bytes:
    """Compute a deterministic L2-normalized float32 vector from ASCII words + CJK 1/2-grams."""
    vec = np.zeros(dim, dtype=np.float64)
    lowered = text.lower()

    def _accumulate(feature: str, weight: float) -> None:
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        bucket = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[bucket] += sign * weight

    def _flush_cjk(run: list[str]) -> None:
        if len(run) >= 2:
            for i in range(len(run) - 1):
                _accumulate(f"c2:{run[i]}{run[i + 1]}", 1.5)
        run.clear()

    for match in _ASCII_WORD_RE.finditer(lowered):
        word = match.group(0)
        _accumulate(f"w:{word}", 1.5)
        if len(word) >= 5:
            # Character 3-grams add mild morphological similarity for English stems
            for i in range(len(word) - 2):
                _accumulate(f"g:{word[i : i + 3]}", 0.35)

    cjk_run: list[str] = []
    for ch in lowered:
        if is_cjk_char(ch):
            _accumulate(f"c1:{ch}", 1.0)
            cjk_run.append(ch)
        else:
            _flush_cjk(cjk_run)
    _flush_cjk(cjk_run)

    norm = float(np.linalg.norm(vec))
    if norm <= 0.0:
        fallback_digest = hashlib.blake2b(text.encode("utf-8"), digest_size=4).digest()
        vec[int.from_bytes(fallback_digest, "little") % dim] = 1.0
    return pack_embedding_vector(vec.tolist())


class DeterministicEmbeddingClient:
    """100% offline deterministic EmbeddingClient (dim=128, float32 L2-normalized)."""

    def __init__(
        self,
        *,
        token_counter: CJKTokenCounter | None = None,
        model_id: str = DETERMINISTIC_EMBEDDING_MODEL_ID,
        embedding_fingerprint: str = DETERMINISTIC_EMBEDDING_FINGERPRINT,
        dim: int = DETERMINISTIC_EMBEDDING_DIM,
    ) -> None:
        self._counter = token_counter or CJKTokenCounter()
        self._model_id = model_id
        self._fingerprint = embedding_fingerprint
        self._dim = dim

    async def embed(self, texts: Sequence[str]) -> EmbeddingResponse:
        if not texts:
            raise ProviderError("Empty embedding batch", retryable=False, reason="empty_batch")
        vectors = [_hash_text_vector(text, dim=self._dim) for text in texts]
        prompt_tokens = sum(self._counter.count(text) for text in texts)
        return EmbeddingResponse(
            model_id=self._model_id,
            vectors=vectors,
            embedding_fingerprint=self._fingerprint,
            usage=TokenUsage(
                prompt_tokens=prompt_tokens,
                cached_tokens=0,
                completion_tokens=0,
            ),
        )


def _parse_attrs(attr_text: str) -> dict[str, str]:
    return {m.group(1): html_unescape(m.group(2)) for m in _ATTR_RE.finditer(attr_text)}


class DeterministicLLMClient:
    """100% offline deterministic LLMClient using extraction_hint with rule-based fallback."""

    def __init__(
        self,
        *,
        alias_table: AliasTable,
        token_counter: CJKTokenCounter | None = None,
        model_id: str = DETERMINISTIC_LLM_MODEL_ID,
    ) -> None:
        self._alias_table = alias_table
        self._counter = token_counter or CJKTokenCounter()
        self._model_id = model_id
        self._hints_by_source_id: dict[str, ExtractionHint] = {}
        self._seen_system_prompts: set[str] = set()

    def register_hint(self, source_id: str, hint: ExtractionHint) -> None:
        """Associate an optional extraction_hint with a concrete ingested source_id."""
        self._hints_by_source_id[source_id] = hint

    def _build_hint_operations(
        self,
        hint: ExtractionHint,
    ) -> list[dict[str, Any]]:
        operations: list[dict[str, Any]] = []
        for op in hint.operations:
            resolved_refs = [
                self._alias_table.resolve_artifact_ref(alias) for alias in op.supersedes_aliases
            ]
            operations.append(
                {
                    "action": op.action,
                    "visibility": op.visibility,
                    "kind": op.kind,
                    "title": op.title,
                    "summary": op.summary,
                    "confidence": float(op.confidence),
                    "valid_from": op.valid_from,
                    "supersedes_refs": resolved_refs,
                }
            )
        return operations

    def _build_fallback_operations(self, content: str) -> list[dict[str, Any]]:
        summary = truncate_utf8_scalar(
            sanitize_multiline_text(content).strip(), MAX_SUMMARY_BYTES
        ).strip()
        if not summary:
            return []

        single_line = sanitize_single_line_text(summary).strip()
        first_sentence = re.split(r"[.!?\n。！？]", single_line, maxsplit=1)[0].strip()
        raw_title = first_sentence if first_sentence else single_line
        title = truncate_utf8_scalar(raw_title, min(120, MAX_TITLE_BYTES)).strip()
        if not title:
            title = truncate_utf8_scalar(single_line, MAX_TITLE_BYTES).strip()
        if not title:
            return []

        return [
            {
                "action": "create",
                "visibility": "self",
                "kind": "fact",
                "title": title,
                "summary": summary,
                "confidence": 0.85,
                "valid_from": None,
                "supersedes_refs": [],
            }
        ]

    async def generate_structured(
        self,
        messages: Sequence[Mapping[str, Any]],
        output_schema: Mapping[str, Any],
    ) -> StructuredLLMResponse:
        del output_schema
        system_texts: list[str] = []
        user_texts: list[str] = []
        for msg in messages:
            role = msg.get("role")
            content = str(msg.get("content", ""))
            if role == "system":
                system_texts.append(content)
            else:
                user_texts.append(content)

        system_joined = "\n".join(system_texts)
        user_joined = "\n".join(user_texts)

        source_id = ""
        source_content = ""
        m_src = _SOURCE_TAG_RE.search(user_joined)
        if m_src is not None:
            src_attrs = _parse_attrs(m_src.group(1))
            source_id = src_attrs.get("source_id", "")
            source_content = html_unescape(m_src.group(2))

        hint = self._hints_by_source_id.get(source_id)
        if hint is not None:
            operations = self._build_hint_operations(hint)
        else:
            operations = self._build_fallback_operations(source_content)

        data: dict[str, Any] = {"operations": operations}
        serialized = json.dumps(data, allow_nan=False, ensure_ascii=False, separators=(",", ":"))

        sys_tokens = self._counter.count(system_joined) if system_joined else 0
        user_tokens = self._counter.count(user_joined) if user_joined else 0
        prompt_tokens = sys_tokens + user_tokens

        # Realistic static system prefix caching on repeated calls
        if system_joined and system_joined in self._seen_system_prompts:
            cached_tokens = min(sys_tokens, prompt_tokens)
        else:
            cached_tokens = 0
            if system_joined:
                self._seen_system_prompts.add(system_joined)

        completion_tokens = self._counter.count(serialized)
        return StructuredLLMResponse(
            model_id=self._model_id,
            data=data,
            usage=TokenUsage(
                prompt_tokens=prompt_tokens,
                cached_tokens=cached_tokens,
                completion_tokens=completion_tokens,
            ),
        )


@dataclass(frozen=True, slots=True)
class LiveModeConfig:
    """Environment-only configuration for optional live OpenAI-compatible mode."""

    api_base: str
    api_key: str = field(repr=False)
    llm_model: str
    embed_model: str | None
    embed_api_base: str | None
    embed_api_key: str | None = field(repr=False)
    timeout_s: float


def load_live_mode_config(env: Mapping[str, str] | None = None) -> LiveModeConfig:
    """Load and validate live-mode configuration strictly from LOCIMEM_EVAL_* env vars."""
    source_env = os.environ if env is None else env
    api_base = source_env.get("LOCIMEM_EVAL_API_BASE", "").strip()
    api_key = source_env.get("LOCIMEM_EVAL_API_KEY", "").strip()
    llm_model = source_env.get("LOCIMEM_EVAL_LLM_MODEL", "").strip()
    if not api_base:
        raise ValidationError("LOCIMEM_EVAL_API_BASE is required in live mode")
    if not api_key:
        raise ValidationError("LOCIMEM_EVAL_API_KEY is required in live mode")
    if not llm_model:
        raise ValidationError("LOCIMEM_EVAL_LLM_MODEL is required in live mode")

    embed_model_raw = source_env.get("LOCIMEM_EVAL_EMBED_MODEL", "").strip()
    embed_model = embed_model_raw or None
    embed_api_base = source_env.get("LOCIMEM_EVAL_EMBED_API_BASE", "").strip() or api_base
    embed_api_key = source_env.get("LOCIMEM_EVAL_EMBED_API_KEY", "").strip() or api_key

    timeout_raw = source_env.get("LOCIMEM_EVAL_TIMEOUT_S", "").strip()
    if not timeout_raw:
        timeout_s = 30.0
    else:
        try:
            timeout_s = float(timeout_raw)
        except ValueError as exc:
            raise ValidationError("LOCIMEM_EVAL_TIMEOUT_S must be a positive float") from exc
        if not math.isfinite(timeout_s) or timeout_s <= 0.0:
            raise ValidationError("LOCIMEM_EVAL_TIMEOUT_S must be finite and > 0")

    return LiveModeConfig(
        api_base=api_base,
        api_key=api_key,
        llm_model=llm_model,
        embed_model=embed_model,
        embed_api_base=embed_api_base if embed_model else None,
        embed_api_key=embed_api_key if embed_model else None,
        timeout_s=timeout_s,
    )


def collect_live_secret_canaries(env: Mapping[str, str] | None = None) -> set[str]:
    """Collect configured live-mode secret and endpoint env values for G5 zero-text audit."""
    source_env = os.environ if env is None else env
    canaries: set[str] = set()
    for var_name in LIVE_SECRET_ENV_VARS:
        val = source_env.get(var_name, "").strip()
        if not val:
            continue
        canaries.add(val)
        if var_name.endswith("_API_BASE"):
            stripped = val.rstrip("/")
            if stripped:
                canaries.add(stripped)
            parsed = urllib.parse.urlparse(stripped)
            if parsed.netloc:
                canaries.add(parsed.netloc)
    return canaries


_LIVE_MAX_RETRIES = 4
_LIVE_RETRY_BASE_S = 0.5
_LIVE_RETRY_MAX_WAIT_S = 10.0


def _retry_delay_s(attempt: int, retry_after_header: str | None = None) -> float:
    if retry_after_header is not None:
        try:
            parsed = float(retry_after_header.strip())
            if math.isfinite(parsed) and parsed > 0.0:
                return min(parsed, _LIVE_RETRY_MAX_WAIT_S)
        except ValueError:
            pass
    base = min(_LIVE_RETRY_BASE_S * (2**attempt), _LIVE_RETRY_MAX_WAIT_S)
    return min(base + random.uniform(0.0, 0.25 * base), _LIVE_RETRY_MAX_WAIT_S)


def _post_json_once(
    url: str,
    api_key: str,
    body: bytes,
    timeout_s: float,
) -> tuple[bytes, None, None] | tuple[None, ProviderError, str | None]:
    req = urllib.request.Request(
        url=url,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return resp.read(), None, None
    except urllib.error.HTTPError as exc:
        try:
            code = exc.code
            retryable = code == 429 or 500 <= code < 600
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
        finally:
            exc.close()
        return (
            None,
            ProviderError(
                f"HTTP provider error ({code})",
                retryable=retryable,
                reason=f"http_{code}",
            ),
            retry_after,
        )
    except TimeoutError:
        return (
            None,
            ProviderError("Provider request timed out", retryable=True, reason="timeout"),
            None,
        )
    except urllib.error.URLError:
        return (
            None,
            ProviderError(
                "Provider network request failed",
                retryable=True,
                reason="network_error",
            ),
            None,
        )
    except (http.client.HTTPException, OSError):
        return (
            None,
            ProviderError(
                "Provider transport error",
                retryable=True,
                reason="transport_error",
            ),
            None,
        )
    except ValueError:
        return (
            None,
            ProviderError(
                "Invalid provider endpoint configuration",
                retryable=False,
                reason="invalid_endpoint",
            ),
            None,
        )


async def _post_json(
    url: str,
    api_key: str,
    payload: Mapping[str, Any],
    timeout_s: float,
) -> dict[str, Any]:
    body = json.dumps(payload, allow_nan=False, ensure_ascii=False).encode("utf-8")
    raw_bytes: bytes | None = None
    for attempt in range(_LIVE_MAX_RETRIES + 1):
        raw_bytes, err, retry_after = await asyncio.to_thread(
            _post_json_once, url, api_key, body, timeout_s
        )
        if err is None:
            break
        if err.retryable and attempt < _LIVE_MAX_RETRIES:
            await asyncio.sleep(_retry_delay_s(attempt, retry_after))
            continue
        raise err

    if raw_bytes is None:
        raise ProviderError(
            "Provider returned invalid JSON",
            retryable=False,
            reason="invalid_json",
        )

    try:
        decoded = raw_bytes.decode("utf-8", errors="strict")
        return parse_strict_json_object(decoded)
    except Exception:
        raise ProviderError(
            "Provider returned invalid JSON",
            retryable=False,
            reason="invalid_json",
        ) from None


def _parse_usage_dict(raw_usage: Any, *, include_completion: bool) -> TokenUsage | None:
    if not isinstance(raw_usage, dict):
        return None
    prompt_tokens = raw_usage.get("prompt_tokens")
    if type(prompt_tokens) is not int or prompt_tokens < 0:
        return None
    cached_tokens = 0
    details = raw_usage.get("prompt_tokens_details")
    if isinstance(details, dict):
        raw_cached = details.get("cached_tokens")
        if type(raw_cached) is int and 0 <= raw_cached <= prompt_tokens:
            cached_tokens = raw_cached
    completion_tokens = 0
    if include_completion:
        raw_comp = raw_usage.get("completion_tokens", 0)
        if type(raw_comp) is int and raw_comp >= 0:
            completion_tokens = raw_comp
    return TokenUsage(
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        completion_tokens=completion_tokens,
    )


def _extract_response_model_id(response: Mapping[str, Any], fallback: str) -> str:
    raw_model = response.get("model")
    if isinstance(raw_model, str):
        cleaned = normalize_model_id(raw_model)
        if cleaned is not None:
            return cleaned
    return normalize_model_id(fallback) or "unknown"


class OpenAICompatibleLLMClient:
    """Minimal stdlib OpenAI-compatible LLMClient strictly scoped to eval/ live mode."""

    def __init__(self, config: LiveModeConfig) -> None:
        self._endpoint = f"{config.api_base.rstrip('/')}/chat/completions"
        self._api_key = config.api_key
        self._model_id = config.llm_model
        self._timeout_s = config.timeout_s

    async def generate_structured(
        self,
        messages: Sequence[Mapping[str, Any]],
        output_schema: Mapping[str, Any],
    ) -> StructuredLLMResponse:
        payload = {
            "model": self._model_id,
            "messages": [dict(m) for m in messages],
            "temperature": 0,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "locimem_extraction",
                    "strict": True,
                    "schema": dict(output_schema),
                },
            },
        }
        response = await _post_json(
            self._endpoint,
            self._api_key,
            payload,
            self._timeout_s,
        )
        try:
            choices = response["choices"]
            if not isinstance(choices, list) or not choices:
                raise ValueError("missing choices")
            message = choices[0]["message"]
            content = message["content"]
            if not isinstance(content, str):
                raise ValueError("non-string content")
            parsed_data = parse_strict_json_object(content)
            model_id = _extract_response_model_id(response, self._model_id)
            usage = _parse_usage_dict(response.get("usage"), include_completion=True)
            return StructuredLLMResponse(
                model_id=model_id,
                data=parsed_data,
                usage=usage,
            )
        except Exception:
            raise ProviderError(
                "Malformed structured LLM response",
                retryable=False,
                reason="invalid_schema_response",
            ) from None


class OpenAICompatibleEmbeddingClient:
    """Minimal stdlib OpenAI-compatible EmbeddingClient strictly scoped to eval/ live mode."""

    def __init__(self, config: LiveModeConfig) -> None:
        if not config.embed_model or not config.embed_api_base or not config.embed_api_key:
            raise ValidationError("Embedding model and endpoint are required for live embeddings")
        self._endpoint = f"{config.embed_api_base.rstrip('/')}/embeddings"
        self._api_key = config.embed_api_key
        self._model_id = config.embed_model
        self._timeout_s = config.timeout_s

    async def embed(self, texts: Sequence[str]) -> EmbeddingResponse:
        if not texts:
            raise ProviderError("Empty embedding batch", retryable=False, reason="empty_batch")
        payload = {
            "model": self._model_id,
            "input": list(texts),
        }
        response = await _post_json(
            self._endpoint,
            self._api_key,
            payload,
            self._timeout_s,
        )
        try:
            raw_data = response["data"]
            if not isinstance(raw_data, list) or len(raw_data) != len(texts):
                raise ValueError("embedding count mismatch")
            indexed_items: list[tuple[int, Mapping[str, Any]]] = []
            seen_indices: set[int] = set()
            for item in raw_data:
                if not isinstance(item, Mapping):
                    raise ValueError("embedding entry must be an object")
                idx = item.get("index")
                if type(idx) is not int or idx in seen_indices:
                    raise ValueError("invalid or duplicate embedding index")
                seen_indices.add(idx)
                indexed_items.append((idx, item))
            if seen_indices != set(range(len(texts))):
                raise ValueError("embedding index set mismatch")
            indexed_items.sort(key=lambda pair: pair[0])

            vectors: list[bytes] = []
            dim: int | None = None
            for _, item in indexed_items:
                raw_vec = item["embedding"]
                packed = pack_embedding_vector(raw_vec)
                vec_dim = len(packed) // 4
                if dim is None:
                    dim = vec_dim
                elif vec_dim != dim:
                    raise ValueError("inconsistent embedding dimensions")
                vectors.append(packed)

            model_id = _extract_response_model_id(response, self._model_id)
            fp_raw = sanitize_single_line_text(f"openai:{model_id}:{dim or 0}").strip()
            fingerprint = (
                truncate_utf8_scalar(fp_raw, MAX_EMBEDDING_FINGERPRINT_BYTES).strip()
                or "openai-embed"
            )
            usage = _parse_usage_dict(response.get("usage"), include_completion=False)
            return EmbeddingResponse(
                model_id=model_id,
                vectors=vectors,
                embedding_fingerprint=fingerprint,
                usage=usage,
            )
        except Exception:
            raise ProviderError(
                "Malformed embedding response",
                retryable=False,
                reason="invalid_embedding_response",
            ) from None
