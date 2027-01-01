# Code Review Guidelines

Apply [AGENTS.md](AGENTS.md) and the affected contract. Focus on real defects introduced by the change and concrete decisions the author must make.

## Establish the Behavior

- Read the related issue or RFC, the diff, and affected callers. Follow public operations across storage, scope filtering, and observability boundaries; reading an isolated helper rarely establishes correctness.
- Support every finding with concrete inputs or state, expected behavior, and actual behavior. Prefer a minimal reproduction through the public API. Distinguish executed verification from code-path analysis and hypotheses.
- Run relevant checks. Prefer empirical verification on real SQLite or upstream source over paper speculation when evaluating thresholds, concurrency locks, or design trade-offs. Do not claim real database or end-to-end acceptance from a mock alone. Passing tests do not dismiss a demonstrated defect, and missing tests alone do not prove one.

## Separate Defects from Design Choices

- Treat demonstrated correctness failures as blocking defects: privacy boundary leaks, invalid persisted state, data loss, broken concurrency or rollback semantics, schema ABI violations, or broken public API contracts. State the required behavior without dictating a single preferred implementation.
- Label alternative abstractions, naming preferences, or non-critical optimizations as `Design note (non-blocking)` and explain the concrete trade-off. Quantify performance concerns against real scale, latency, or token budgets rather than speculating.
- Do not demand backward compatibility for legacy or unreleased inputs unless a published contract promises it. However, silently accepting input that later fails to read or migrate is a defect.

## Check LociMem Invariants

Verify every invariant in [AGENTS.md](AGENTS.md), paying special attention to these failure-prone areas:

- **Privacy, attribution, and write authority:**
  - Confirm explicit `tenant_id` and `scope_id` on every read, write, and query, with zero `dm:`-to-group recall paths and immutable `sender_id` binding.
  - Check symmetric authorization guards across `supersede`, `retire`, and `new_kind` so untrusted group messages cannot poison `persona:`, shared group rules, or another member's memory.
  - Confirm policy and storage checks fail closed without relying on `assert`, widening scopes, or bypassing rate or write-authority guards.
  - Confirm engine and orchestration code delegates scope validation to `ScopePolicy` instead of parsing scope prefix strings directly, raises typed exceptions for host out-of-band errors, and returns structured failure results only for LLM tool-argument errors.
  - Confirm prompt and tool exit paths sanitize text, truncate unescaped strings by character count, and XML-escape in one pass without splitting entities or closing tags.
- **Core, storage, and export boundaries:**
  - Confirm zero chat-framework or IM SDK imports in `src/locimem/`, and no host objects or LLM callbacks in storage or retrieval interfaces.
  - Confirm `asyncio.CancelledError` propagates untouched after rollback cleanup, and heavy ranking, sanitization, or vector work runs off the `asyncio` event loop.
  - Confirm minimal `locimem.__all__`, private subpackage files prefixed with `_`, explicit `__all__` on public `src/locimem/` modules only (omit `__all__` on private `_*.py`, `tests/`, and non-packaged `eval/` modules), and consistent repository naming (short unit suffixes `_s`/`_ms`/`_us`/`_bytes`/`_chars`, no `is_*` schema booleans, consistent count naming, no redundant `: Final[...]` boilerplate).
  - Confirm external boundaries validate once — including constructor dependency injection (`store`, `policy`, `clock`, `token_counter`, providers) and return values from external plugins (`ScopePolicy.*_filter()`, `Clock.now()`, `TokenCounter.count()`) — while pushing back on redundant defensive checks in pure internal helpers, duplicated constants/helpers across files (especially after parallel edits), single-use top-level `Literal` aliases, speculative CLI flags, dead fallback heuristics, and repetitive imperative schema checks replaceable by declarative Pydantic models.
  - When boundary validation uses Pydantic models (especially after refactoring imperative checks), verify byte-capped fields enforce UTF-8 byte limits via `validate_utf8_str` rather than `Field(max_length=...)` (which counts Unicode characters and lets multi-byte CJK overflows slip through), and check negative edge inputs (`null`, `[]`, `bool` as `int`, `NaN`, extra keys).
  - Confirm source and `eval/` comments describe intent directly without numbered stage/step prefixes (`Stage 1:`, `Step 1:`), decorative banners, or temporary review tags.
  - Confirm corrupted-row `StorageError` messages never embed raw persisted text such as Pydantic `input_value` payloads or forward raw validation causes into logs.
  - Confirm LLM tool and extraction schemas avoid unconstrained arbitrary JSON objects for strict structured-output compatibility, and reject dead parameters that are validated and then discarded.
  - Confirm `SQLiteMemoryStore` and `aiosqlite` callers and scripts always close connections in `finally` blocks or context managers so non-daemon worker threads never hang processes on error.
- **Cross-language SQLite Schema ABI:**
  - Confirm UUIDv7 primary keys only (never `rowid`), standard SQL types, UTF-8 JSON, and little-endian `float32` BLOBs only (never `pickle`).
  - Confirm SQLite DDL byte and range constraints stay 1:1 aligned with boundary model validators.
  - Confirm immutable versioned `.sql` migration files stay byte-for-byte aligned with RFC DDL golden SHA-256 checksums, remain exempt from license header injection in [.licenserc.yaml](.licenserc.yaml), and stay locked by black-box tests.
- **Observability and evaluation:**
  - Confirm online recall traces and cost ledgers record metadata and metrics only — zero raw chat, query, derived memory text, unsalted content/query hashes, or raw exception messages — with homogeneous operation taxonomies and full token metering on every engine-initiated LLM or embedding call.
  - Require apples-to-apples `eval/` A/B evidence against both the current baseline and the raw-source retrieval baseline for algorithm, scoring, or prompt changes, separating controlled snapshot ablation from fresh `--live` runs so LLM extraction variance is not conflated with retrieval scoring changes.
  - Confirm `--live` providers retry transient `429`/`5xx`/transport failures with bounded backoff (`Retry-After`) instead of silently degrading embeddings to zero.
  - Confirm `eval/` security gates (G1–G5) fail closed: no `0/0` empty pass on full runs, dual security and benign-utility oracles, UTF-8 byte canary scanning covering JSON-escaped forms and tool arguments with ASCII word-boundary matching (including across JSON escape boundaries) for `<= 7`-byte ASCII words and strict substring scanning for longer text, CJK, secrets, and SHA-256 digests, and zero disk writes when G5 detects a leak.
  - Confirm `eval/` Markdown A/B and calibration reports never compare unequal-denominator arms without explicit shared-suite deltas or conflate single-slice calibration passes with cross-profile adoption.
- **Test quality and bloat prevention:**
  - Require new tests to cover observable public behavior, end-to-end workflows, or concrete regressions and invariants.
  - Push back on field-boilerplate tests, private implementation checks (call counts/order, static grepping), exhaustive mock-error matrices, trivial tooling/harness unit tests, duplicate mocked suites, decorative banner dividers, numbered step comments, and temporary review-ID tags.
  - Prefer equivalence-class parameterization and shared test factories over copy-pasted fixtures.
  - Push back on bloated test doubles and hand-forwarded protocol wrappers (`Fake*` / `FaultInjecting*`) that mirror every method just to fault one; prefer minimal `__getattr__` proxies and remove unused fake helpers or parameters.
- **Bilingual docs and public hygiene:**
  - When public interfaces, schema ABI, or scope semantics change, verify synchronized updates across [README.md](README.md) ↔ [README_CN.md](README_CN.md), `docs/en/` ↔ `docs/zh/`, and [SECURITY.md](SECURITY.md).
  - Confirm RFCs use short layer-focused filenames, stay self-contained with strict chronological dependencies — no references to living docs like [SECURITY.md](SECURITY.md) or later RFC numbers — frame cross-language properties as ABI and format interoperability without committing to future language rewrites, and keep normative rules out of long or nested parentheses.
  - Confirm ADRs omit private module paths, internal identifiers, internal round nicknames, redundant columns, 1D grid-step alternatives, and parenthetical replay numbers; verify canonical model/benchmark/gate names, explicit shared-suite or `G5`-only scope notes, and compatibility wording distinguishing default-value changes from API-signature changes.
  - Verify source license headers match [.licenserc.yaml](.licenserc.yaml), with zero private host details, secrets, or local-only links.

## Write Useful Comments

- Be concise and direct: state the failure, the evidence, and the required outcome. Attach each finding to the smallest relevant line range.
- Use one thread per root issue instead of repeating the same comment across mirrored paths or files.
- Put blocking correctness findings first and label non-blocking design notes separately. Skip style nitpicks, generic checklists, and filler praise.
- Keep routine test pass logs out of review comments; include failing examples or material verification limits when they clarify a finding.
