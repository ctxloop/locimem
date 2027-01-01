# Repository Guidelines

Guidelines for contributors and AI agents working on **LociMem** (`locimem`), an embedded, single-file long-term memory engine for IM group chats and direct messages. See [REVIEW.md](REVIEW.md) for code review guidelines.

## Project Structure

```text
locimem/
├── src/locimem/   # Core memory engine package (explicit public exports)
├── docs/          # Bilingual ADRs and RFCs (docs/en/, docs/zh/)
├── eval/          # Offline benchmarks and A/B evaluation
└── tests/         # Black-box automated tests
```

## Development Commands

- `uv sync` — install runtime and dev dependencies into `.venv`
- `uv run pytest` — run the test suite
- `uv run basedpyright src tests eval` — run static type checks
- `uv run ruff check src tests eval` — run linter checks
- `uv run ruff format --check src tests eval` — verify code formatting

## Architectural Invariants

1. **Zero host coupling:** `src/locimem/` must never import or depend on any chat framework, bot host, or IM platform SDK.
2. **Pure data and storage boundary:** Isolate storage, search, and any future extension access behind narrow, coarse-grained interfaces. Keep backend-specific SQL out of core business logic. Data and retrieval interfaces must never accept host objects or LLM callbacks, so backends stay independently replaceable without fine-grained FFI chatter.
3. **Cross-language SQLite Schema ABI:** Use **UUIDv7** for persistent primary keys and never expose `rowid`. Persist only standard SQL types, UTF-8 JSON, and fixed little-endian `float32` vector BLOBs; never use `pickle` or language-specific serialization.
4. **Multi-tenant, four-quadrant privacy and write-authority isolation:**
   - Every table and query must explicitly carry `tenant_id` and canonical `scope_id`: `persona:{persona_id}`, `group:{platform}:{group_id}`, `group:{platform}:{group_id}:user:{sender_id}`, or `dm:{platform}:{sender_id}`.
   - Never recall `dm:` memory into any group chat.
   - Key group-member memory by immutable `sender_id`, never by mutable display names.
   - Enforce origin-bound write authority and fail closed on policy or storage errors, so untrusted group-member messages cannot poison shared group rules, forge another member's memory, or launder into `persona:` memory.
   - Delegate scope construction, validation, and authorization to `ScopePolicy`; never parse `persona:`, `group:`, `:user:`, or `dm:` strings directly in engine or storage code.
5. **Non-blocking hot path and cache friendliness:** Online recall must not perform blocking heavy I/O or starve the caller's async runtime; offload CPU-bound work from the main async loop. Return structured payloads for temporary context injection without mutating stable system prompt prefixes or conversation history.
6. **No passive reinforcement and decoupled static KB:** Automatic context injection must not reinforce memory strength or access counts; only explicit reads do. Keep large static document or PDF RAG decoupled from chat memory tables.

## Engineering, Testing, and Evaluation

### Runtime and Storage

- Target Python 3.12+, `asyncio`-first, with Pydantic v2 at API and data boundaries.
- **Validate once at external boundaries, trust types internally:** Validate untrusted inputs and normalize type errors to `ValidationError` / `StorageError` at external boundaries — public API entrypoints, constructor-injected dependencies, return values from external plugins/providers (`ScopePolicy`, `Clock`, `TokenCounter`, LLM/embedding clients), and persisted rows. Avoid repeating defensive `isinstance` or constant-bound checks inside private helpers that only receive already-validated data or frozen config/constants.
- **Declarative schemas and UTF-8 byte bounds:** Prefer declarative Pydantic models and single-source constants (reusing `locimem.identifiers` limits and validators) over repetitive imperative `isinstance`/key-set checks or duplicated aliases. Because `Field(max_length=...)` counts Unicode code points rather than UTF-8 bytes, enforce byte-capped text fields (such as `title` and `summary`) with UTF-8 byte validators (`validate_utf8_str`) so multi-byte CJK inputs stay 1:1 aligned with SQLite DDL byte limits.
- **Code hygiene and post-parallel consolidation:** Write intent-focused comments without numbered step/stage prefixes (`Stage 1:`, `Step 1:`), decorative banners, or temporary review tags. After multi-file or multi-agent parallel work, run a cross-file consolidation pass to deduplicate shared boundary helpers, constants, and defensive boilerplate so code density matches existing core modules.
- Use single-file SQLite with zero required external services and no heavy ORM: `aiosqlite`, WAL mode, `isolation_level=None`, explicit `BEGIN IMMEDIATE` via an async single-writer queue, short read transactions, and explicit numbered SQL migrations.
- Default to standard SQLite `float32` BLOBs with SQL pre-filtering and `numpy` exact cosine search (zero default native C extensions); keep optional vector accelerators out of core until justified by `eval/` benchmarks.
- Pair deterministic zero-dictionary CJK FTS5 indexing with raw-source FTS fallback to mitigate distillation loss.

### Public API, Naming, and Export Hygiene

- Keep top-level `locimem.__all__` minimal: host-facing entrypoints, core models, errors, and provider/runtime protocols.
- Keep storage and policy extension interfaces (SPIs) and internal helpers in submodules.
- Give each cohesive subsystem one canonical submodule for its protocols, models, and default implementations instead of scattering them across unrelated packages.
- Prefix internal subpackage modules with `_`, and declare explicit `__all__` on public modules under `src/locimem/` only (omit `__all__` in private `_*.py`, `tests/`, and non-packaged `eval/` modules).
- Follow unified snake_case naming across code, schemas, and datasets:
  - **Units:** short suffixes `_s`, `_ms`, `_us`, `_bytes`, `_chars` (never `_seconds` or `_milliseconds`).
  - **Timestamps:** past-participle `*_at` (`created_at`, `last_accessed_at`), `valid_from`, and cutoff params `since` / `older_than`.
  - **Identifiers & refs:** singular `*_id` / `*_ref`, plural `*_ids` / `*_refs`.
  - **Booleans:** state adjectives, past participles, or action phrases without `is_` (`allowed`, `abstained`, `source_fallback`, `privacy_probe`).
  - **Counts:** keep one style per model — prefer plural or `total_*` nouns (`total_candidates`, `capped_hits`, `budget_skipped`, `total_cases`), reserving `*_count` only when the plural noun would collide with a collection field in the same payload.
  - **Bounds & constants:** concise 2–3 word `max_*` / `min_*` / `*_limit` config keys; `UPPER_SNAKE_CASE` module constants without redundant `: Final[...]` boilerplate.

### Observability and Evaluation

- Emit structured local traces and `locimem` controlled-degradation logs with metadata and metrics only; never persist or log raw text, unsalted hashes, raw exceptions/tracebacks, or sensitive context IDs.
- Meter token usage for every engine-initiated LLM and embedding call.
- Keep `eval/` datasets and core assertions in structured, language-agnostic formats such as JSONL.
- Keep `eval/` fixtures dual-mode compatible (offline deterministic and `--live`), pairing dual security/utility oracles and near-miss distractors with fail-closed zero-text reporting (never write leaked reports to disk).
- Retry transient `--live` provider errors (`429`, `5xx`, transport) with bounded backoff and `Retry-After` handling so rate limiting never silently degrades embeddings to zero.
- Before merging retrieval, scoring, consolidation, or prompt changes, run apples-to-apples A/B benchmarks in `eval/` against both the current baseline and a raw-source retrieval baseline, covering public benchmarks like LoCoMo and LongMemEval plus multi-speaker privacy, write-authority poisoning, and contradiction regressions. Isolate scoring changes on frozen SQLite snapshots before confirming the winning candidate with fresh `--live` runs across at least two embedding models.

### Black-Box Testing (`pytest`)

- Name tests `test_*.py` and `test_*`.
- Keep only high-value tests that survive refactors: observable behavior through public APIs, end-to-end workflows, and concrete regressions or invariants — including DM-to-group zero leakage, write-authority poisoning prevention, concurrency/conflicts, bitemporal invalidation, and trace replay.
- Run tests against real temporary SQLite databases and deterministic fake LLM/embedding stubs. Always distinguish real execution from stubs when reporting verification.
- Do not add boilerplate field/schema tests, implementation-coupled tests (private helpers, call order/counts, static grep over docs/prompts/YAML), exhaustive mock-error matrices for normalized errors, unit tests for simple tooling or `eval/` harnesses, or mocked suites duplicating real behavior tests.
- Keep test doubles and fault-injection harnesses minimal: wrap only the specific method under fault injection (delegating the rest via lightweight proxies or `__getattr__`), and remove unused fake methods, factories, or dead parameters instead of hand-forwarding entire protocols.

## Documentation and Public Hygiene

- Keep bilingual docs strictly mirrored in filename, numbering, semantics, and public references: [README.md](README.md) ↔ [README_CN.md](README_CN.md), `docs/en/adr/` ↔ `docs/zh/adr/`, and `docs/en/rfcs/` ↔ `docs/zh/rfcs/`.
- Use bilingual RFCs for major design proposals and bilingual ADRs for finalized decisions, including rejected experiments with evidence.
- Keep RFC filenames short and layer-focused. Keep RFCs self-contained with strict chronological dependencies — never reference living docs like [SECURITY.md](SECURITY.md) or forward-reference later RFC numbers — frame cross-language properties as format and ABI interoperability rather than commitments to future multi-language rewrites, and promote `Status` to `Accepted` before implementation.
- Keep ADRs architecture-level and concise: cite public components and RFC-aligned semantic parameter names instead of private module paths or internal identifiers. Record only independent rejected mechanisms (not 1D grid steps), drop logically equivalent columns and repeated dataset counts, separate frozen-snapshot ablation from fresh `--live` runs into distinct tables, use canonical model/benchmark/gate names, and distinguish default-value changes from API-signature stability.
- Update docs — including [SECURITY.md](SECURITY.md) for privacy or write-authority changes — whenever public interfaces, schema ABI, or architectural boundaries change; never publish speculative drafts or declare unimplemented features or optional dependencies as active capabilities.
- Keep source file license headers aligned with [.licenserc.yaml](.licenserc.yaml): `Copyright The LociMem Authors.` and `SPDX-License-Identifier: Apache-2.0`.
- Keep all docs, code comments, fixtures, and commits self-contained using repository paths or public URLs only. Never commit secrets, `.env` files, local databases, private host details, or personal configs.
- When the workspace holds multiple change sets or unreviewed RFCs/modules, stage and commit only the explicitly reviewed and approved scope; never sweep unreviewed drafts or separate RFCs into a commit batch.
