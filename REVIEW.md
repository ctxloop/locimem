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

## High-Risk Checks Beyond AGENTS.md

Apply every invariant in [AGENTS.md](AGENTS.md), and double-check these failure-prone areas that are easy to miss in review:

- **Privacy, authority, and exit paths:**
  - Verify symmetric authorization guards across `supersede`, `retire`, and `new_kind`, and confirm fail-closed checks never rely on `assert`.
  - Confirm host out-of-band errors raise typed exceptions while LLM tool-argument errors return structured failure results.
  - Confirm prompt and tool exit paths sanitize text, truncate unescaped strings by character count, and XML-escape in one pass without splitting entities or closing tags.
- **Runtime, schemas, and storage:**
  - Confirm `asyncio.CancelledError` propagates untouched after rollback cleanup, and `SQLiteMemoryStore` / `aiosqlite` callers always close connections in `finally` blocks or context managers so worker threads never hang on error.
  - Check negative edge inputs on Pydantic boundary models (`null`, `[]`, `bool` as `int`, `NaN`, extra keys), and confirm corrupted-row `StorageError` messages never embed raw persisted text (`input_value`) or raw validation causes.
  - Confirm LLM tool and extraction schemas avoid unconstrained arbitrary JSON objects, stay OpenAI `strict: true` compatible (every property in `required`, `["type", "null"]` for nullable fields, bounds enforced in Pydantic), and reject dead parameters that are validated and discarded.
  - Confirm SQLite DDL byte/range constraints match boundary validators 1:1, and immutable versioned `.sql` migrations match RFC golden SHA-256 checksums, stay exempt in [.licenserc.yaml](.licenserc.yaml), and stay locked by black-box tests.
- **Observability and evaluation:**
  - Confirm traces, cost ledgers, and `locimem` degradation logs maintain homogeneous operation taxonomies and never log `str(exc)`, `exc.reason`, `exc_info=True`, `scope_id`, `sender_id`, `model_id`, or `db_path`.
  - Confirm `eval/` security gates (G1–G5) block `0/0` empty passes on full runs, scan UTF-8 bytes across JSON-escaped forms and tool arguments (ASCII word-boundary matching including escape boundaries for `<= 7`-byte ASCII terms; strict substring matching for longer text, CJK, secrets, and SHA-256 digests), and write nothing to disk on a G5 leak.
  - Confirm `eval/` Markdown reports never compare unequal-denominator arms without explicit shared-suite deltas or conflate single-slice calibration passes with cross-profile adoption.
- **Tests and docs:**
  - Prefer equivalence-class parameterization and shared factories over copy-pasted test fixtures.
  - Confirm RFCs keep normative rules out of long or nested parentheses, and ADRs omit internal round nicknames and parenthetical replay numbers.

## Write Useful Comments

- Be concise and direct: state the failure, the evidence, and the required outcome. Attach each finding to the smallest relevant line range.
- Use one thread per root issue instead of repeating the same comment across mirrored paths or files.
- Put blocking correctness findings first and label non-blocking design notes separately. Skip style nitpicks, generic checklists, and filler praise.
- Keep routine test pass logs out of review comments; include failing examples or material verification limits when they clarify a finding.
