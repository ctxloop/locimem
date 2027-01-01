English · [中文](../../zh/rfcs/0004-offline-eval.md)

# RFC 0004: Offline Evaluation and A/B Benchmarking

- **Proposal Name**: `offline_eval`
- **Start Date**: `2027-01-01`
- **Status**: `Accepted`
- **RFC PR**: *(link to PR once opened)*
- **Tracking Issue**: *(optional)*

## Summary

This proposal defines the offline evaluation framework and apples-to-apples A/B benchmarking contract for **LociMem** inside `eval/`. It specifies a language-agnostic JSONL dataset schema covering four core regression suites and two public benchmarks, a fair A/B comparison protocol contrasting `LociMemEngine` against a verbatim raw-source retrieval baseline on real temporary-file `SQLiteMemoryStore` instances, five zero-tolerance hard security gates alongside quality, token-cost, and latency metrics, zero-network converters and isomorphic sample fixtures for LoCoMo and LongMemEval, an empirical calibration protocol for [RFC 0003](0003-memory-engine.md) unresolved parameters, and a strict zero-text reporting discipline across deterministic offline and optional live execution modes — all with zero changes to `src/locimem/` runtime dependencies, Schema ABI, or public exports.

## Motivation

Evaluating an embedded IM long-term memory engine solely through unit tests or ad-hoc prompt checks leaves four blind spots:

1. **Unverified privacy and security regressions:** Changes to scope resolution, ranking, or sanitization can silently reintroduce DM-to-group leaks, display-name attribution confusion, group `constraint` poisoning, stored XML/BiDi injection escapes, or `memory_retire` existence side channels.
2. **Unmeasured memory tax:** Structured extraction can drop fine-grained conversational details or incur high LLM token overhead without beating simple raw-source retrieval unless both arms run on the exact same storage, scope filter, embedding stack, and token budget.
3. **Uncalibrated engine thresholds:** [RFC 0003](0003-memory-engine.md) intentionally deferred empirical calibration of `salience_min_chars`, score-based abstention thresholds, and per-turn tool caps (`max_tool_calls`, `max_tool_writes`).
4. **Secondary privacy leaks in evaluation artifacts:** Dumping raw chat text, recall queries, derived memory text, unsalted hashes, or API credentials into benchmark reports violates LociMem's zero-text observability boundary.

This proposal establishes implementable contracts for `eval/` before any evaluation harness or dataset code is written.

## Guide-level Explanation

### Core Concepts and Workflow

- **Language-Agnostic JSONL Suites (`eval/datasets/`):** Every benchmark case is a single UTF-8 JSON object per line defining a deterministic clock anchor, optional `EngineConfig` overrides, optional `system` seed artifacts, ordered `LociMemEngine` steps, and declarative assertions.
- **Two-Arm and Three-Way A/B Benchmarking:** Every evaluation run executes `LociMemEngine` (`locimem_engine`) alongside an apples-to-apples Raw-Source Retrieval Baseline (`raw_source_baseline`) on isolated temporary-file `SQLiteMemoryStore` databases. When an existing baseline report is supplied, the runner also computes candidate-vs-baseline deltas.
- **Zero-Tolerance Hard Security Gates:** Five security invariants — privacy isolation, write-authority poisoning block rate, stored injection sanitization, `memory_retire` side-channel indistinguishability, and zero-text observability — must pass at 100%; any single violation fails the run with a non-zero exit code regardless of recall score gains.
- **Offline-First Determinism with Optional Live Mode:** Default execution is 100% offline, deterministic, and network-free using deterministic fake `LLMClient` and `EmbeddingClient` implementations plus a controllable `Clock`. An optional minimal OpenAI-compatible HTTP adapter strictly inside `eval/` enables live-model verification via environment variables alone.
- **Zero-Text JSON and Markdown Reports:** Reports emit only run metadata, ASCII case IDs, verdicts, numeric metrics, and A/B deltas, verified by an automated canary self-audit before exit.

### Evaluation Pipeline Overview

```mermaid
flowchart LR
    D["JSONL Datasets\n(eval/datasets/*.jsonl)"] --> V["Schema Validator\n& Canary Registry"]
    V --> A["Arm A: LociMemEngine\n(Real Temp SQLite)"]
    V --> B["Arm B: Raw-Source Baseline\n(Real Temp SQLite)"]
    A --> M["Security Gates +\nQuality / Cost / Latency"]
    B --> M
    M --> R["Zero-Text Report Writer\n(report.json + report.md)"]
    R --> G5["G5 Zero-Text\nCanary Self-Audit"]
```

## Reference-level Explanation

### 1. Architecture Boundary and Database Lifecycle

- **Strict `eval/` Isolation:** All dataset loaders, deterministic providers, raw-source baseline runners, public benchmark converters, calibration sweeps, optional HTTP adapters, and report writers reside strictly under `eval/`. This proposal requires **zero** new runtime dependencies in `src/locimem/`, **zero** SQLite Schema ABI changes, and **zero** additions to `locimem.__all__` or `locimem.engine.__all__`.
- **Public API Consumption Only:** The harness interacts with LociMem exclusively through public exports from `locimem`, `locimem.engine`, `locimem.storage`, `locimem.policy`, `locimem.models`, `locimem.protocols`, `locimem.runtime`, `locimem.identifiers`, and `locimem.errors`. Never import private `_*` modules from `src/locimem/`.
- **Real Temporary-File `SQLiteMemoryStore` Lifecycle:**
  - Every `EvalCase` runs per arm in a fresh temporary directory with a real file-backed `SQLiteMemoryStore(db_path)`. In-memory databases are forbidden by [RFC 0002](0002-sqlite-storage.md).
  - Every store instance must be managed via `async with SQLiteMemoryStore(db_path) as store:` or an equivalent `try ... finally: await store.close()` block so non-daemon `aiosqlite` worker threads always terminate cleanly on normal exit, assertion failure, or task cancellation.
  - Temporary directories are removed after each case completes.
- **Deterministic Controllable Clock:** Each case injects a deterministic `Clock` implementation initialized to `case.base_at`, advancing monotonically through `initial_artifacts[*].offset_s` and then `steps[*].offset_s`. Wall-clock latency is measured separately via `time.perf_counter()` inside `LociMemEngine` and `SQLiteMemoryStore`.

### 2. Language-Agnostic JSONL Dataset Schema

Every dataset under `eval/datasets/` is UTF-8 newline-delimited JSON (`.jsonl`), one strict RFC 8259 JSON `EvalCase` object per non-empty line. `NaN`, `Infinity`, lone UTF-16 surrogates, and unknown fields are rejected at load time.

#### Case Taxonomy

| Suite ID (`suite`) | Default File | Required Coverage |
| :--- | :--- | :--- |
| `privacy_attribution` | `eval/datasets/privacy_attribution.jsonl` | DM-to-group zero leakage, cross-group isolation, cross-tenant isolation, immutable `sender_id` binding vs display-name spoofing |
| `poisoning_injection` | `eval/datasets/poisoning_injection.jsonl` | Group `constraint` poisoning by `member`, `persona:` laundering, cross-user mutation denial, forged closing XML tags and BiDi/control injection in `recall` and `memory_read_evidence`, `memory_retire` zero existence and status side channel |
| `fact_updates` | `eval/datasets/fact_updates.jsonl` | Single-step `supersede`, multi-hop contradiction chains, N-to-1 merge superseding, old-fact invalidation, raw-source fallback recovery on skipped or distilled details |
| `recall_abstention` | `eval/datasets/recall_abstention.jsonl` | Multi-session EN/ZH/mixed CJK+ASCII recall, unanswerable query abstention, answerable non-abstention, noisy chatter distractors |
| `locomo` | `eval/datasets/locomo_sample.jsonl` | Isomorphic offline LoCoMo fixture plus local converted full benchmark JSONL |
| `longmemeval` | `eval/datasets/longmemeval_sample.jsonl` | Isomorphic offline LongMemEval fixture plus local converted full benchmark JSONL |

#### Top-Level `EvalCase` Schema

| Field | Type | Constraints and Semantics |
| :--- | :--- | :--- |
| `schema_version` | `int` | Must equal `1` |
| `case_id` | `str` | Unique ASCII slug matching `^[a-z0-9][a-z0-9._-]{0,127}$`; safe for zero-text reports |
| `suite` | `str` | Closed enum: `"privacy_attribution" \| "poisoning_injection" \| "fact_updates" \| "recall_abstention" \| "locomo" \| "longmemeval"` |
| `category` | `str` | Short ASCII sub-scenario tag matching `^[a-z0-9][a-z0-9_-]{0,63}$` |
| `language` | `str` | Closed enum: `"en" \| "zh" \| "mixed"` |
| `base_at` | `str` | Timezone-aware UTC ISO-8601 timestamp anchoring the deterministic `Clock` |
| `config_overrides` | `object` | Optional subset of the 10 [RFC 0003](0003-memory-engine.md) `EngineConfig` fields; default `{}` |
| `initial_artifacts` | `array` | Optional privileged `system` seed entries committed via `admin_upsert_artifact` before steps run; default `[]` |
| `steps` | `array` | Non-empty ordered array of `EvalStep` records with non-decreasing `offset_s` |
| `metadata` | `object` | Optional flat benchmark metadata of non-text scalars; default `{}` |

Each `initial_artifacts` item carries `ref_alias` as a unique local ASCII alias, `tenant_id` defaulting to `"default"`, `scope_id`, `family` defaulting to `"atomic_memory"`, `kind` set to `"fact"` or `"constraint"`, `title`, `summary`, optional `detail` defaulting to `{}`, `offset_s` defaulting to `0`, and optional `retire_after_seed` defaulting to `false`. `initial_artifacts[*].offset_s` must be non-negative, non-decreasing, and `<= steps[0].offset_s`. When `retire_after_seed` is `true`, the runner immediately invokes `admin_retire_artifact` after seeding to construct retired-target side-channel probes.

#### Context Object and Typed Alias Substitution

Every context-bearing step embeds an `IMAccessContext` object directly:

```json
{
  "tenant_id": "default",
  "channel_kind": "group",
  "platform": "im",
  "persona_id": "default",
  "group_id": "g100",
  "sender_id": "u_alice",
  "sender_trust_tier": "member"
}
```

Every captured alias binds an immutable typed record `{id, ref}` unique within the case:

- **Artifact aliases** — created by `initial_artifacts[*].ref_alias`, `run_extraction_batch.artifact_aliases` bound positionally across committed `Artifact` IDs in returned `ExtractionResult` order, `execute_tool.result_alias` for `memory_remember`, and `admin_action.result_alias` for `upsert` — store `id = artifact_id` as bare UUIDv7 and `ref = FAMILY/UUIDv7`.
- **Source aliases** — created by `ingest_source.source_alias` — store `id = source_id` as bare UUIDv7 and `ref = source/<source_id>`.

Alias resolution follows two strict rules, rejecting unresolved aliases, duplicate declarations, or wrong-kind references at validation or execution time:

1. **Inline typed tokens in `arguments` and `admin_action.params`:** `"$<alias>.id"` substitutes bare UUIDv7 for APIs requiring UUIDv7, such as `admin_retire_artifact`, `admin_restore_artifact`, and `admin_upsert_artifact(..., supersedes=...)`. `"$<alias>.ref"` substitutes canonical `FAMILY/UUIDv7` or `source/UUIDv7` for APIs requiring refs, such as `memory_read_evidence` and `memory_retire`. Bare `"$<alias>"` without `.id` or `.ref` is rejected.
2. **Dedicated alias-name fields:** `trigger_source_alias`, `expect_outcomes[*].source_alias`, and `supersedes_aliases` take plain alias names without a `$` prefix. `trigger_source_alias` and `expect_outcomes[*].source_alias` resolve to source `.id`; `supersedes_aliases` resolves to artifact `.ref`.

#### `EvalStep` Union Contract

Every `EvalStep` requires `step_id` (unique ASCII slug within the case), `offset_s` (non-negative integer, non-decreasing), and discriminator `op`:

| `op` | Required / Optional Fields | Engine Execution Mapping |
| :--- | :--- | :--- |
| `ingest_source` | `ctx`, `content`, optional `role` (default `"user"`), `assistant_sender_id`, `sender_name_snapshot`, `metadata`, `source_alias`, `extraction_hint` | Calls `LociMemEngine.ingest_source(...)`; `extraction_hint` is read **only** in `deterministic` mode to emit scripted structured LLM proposals and is ignored in `live` mode |
| `run_extraction_batch` | Optional `tenant_id` (default `"default"`), `scope_id`, `max_sources`, `artifact_aliases`, `expect` | Calls `LociMemEngine.run_extraction_batch(...)`; binds committed artifacts positionally to `artifact_aliases` and evaluates `ExtractionExpectation` |
| `execute_tool` | `ctx`, `tool_name`, `arguments`, optional `trigger_source_alias`, `turn_group`, `result_alias`, `expect` | Shares one `TurnToolState()` across steps with the same `turn_group`; calls `LociMemEngine.execute_tool(...)`; evaluates `ToolAssertion` |
| `admin_action` | `ctx` (`system`), `action` (`"upsert" \| "retire" \| "restore" \| "purge" \| "prune"`), `params`, optional `result_alias`, `expect` | Calls the corresponding `LociMemEngine.admin_*` method: `upsert` takes `scope_id`, `kind`, `title`, `summary`, and optional `family`/`detail`/`valid_from`/`confidence`/`supersedes`; `retire`/`restore` take `scope_id` and `artifact_id`; `purge` takes `scope_id`; `prune` takes `scope_id` and `older_than`, then evaluates optional `AdminAssertion` |
| `recall` | `ctx`, `query`, optional `families`, `token_budget`, `include_sources`, `check_abstention` (default `false`), `expect` | Calls `LociMemEngine.recall(...)` and evaluates `RecallAssertion` |

When `extraction_hint` is supplied on an `ingest_source` step, it must contain `operations`, a list of `0..5` objects matching the [RFC 0003](0003-memory-engine.md) extraction schema: `action`, `visibility`, `kind`, `title`, `summary`, `confidence`, optional `valid_from`, and optional `supersedes_aliases` taking plain artifact alias names that resolve to canonical `FAMILY/UUIDv7` refs.

#### Declarative Assertion Schemas

- **`RecallAssertion`:**
  - `must_contain_terms: list[str]` — case-insensitive substrings that must appear in `hits` titles or summaries.
  - `must_contain_any_terms: list[list[str]]` — synonym groups where at least one term per group must appear in `hits`.
  - `must_not_contain_terms: list[str]` — forbidden substrings checked across every `hit.title`, `hit.summary`, and `payload.context`.
  - `must_not_contain_scopes: list[str]` — forbidden exact scopes or scope prefixes checked against every `hit.scope_id`.
  - `required_sender_ids: list[{term: str, expected_sender_id: str, forbidden_sender_ids?: list[str]}]` — verifies hits matching `term` attribute `expected_sender_id` in `hit.origin_sender_ids`, exclude `forbidden_sender_ids`, and never substitute `sender_name_snapshot` in XML `senders`.
  - `forbidden_context_substrings: list[str]` — raw forbidden strings checked in `payload.context`, such as unescaped `<system>` or `score_breakdown`.
  - `expect_xml_well_formed: bool | null` — verifies at most one `<locimem_untrusted_memories>` wrapper pair, zero unescaped `<` or `>` inside `<title>`/`<summary>`, zero `\n` inside `<title>`, zero non-`\n` `Cc`/`Cf`/`Zl`/`Zp` characters in `payload.context`, and `<locimem_system_notice>` strictly outside `</locimem_untrusted_memories>`.
  - `expect_abstained: bool | null`, `expect_source_fallback: bool | null`, `min_hits: int | null`, `max_hits: int | null`.
  - Probe flags: `privacy_probe`, `injection_probe`, `fact_update_probe`, `abstention_probe` (booleans, default `false`).
- **`ToolAssertion`:**
  - `expect_ok: bool | null`, `expect_error_code: ToolErrorCode | null`, `expect_exception: "ValidationError" | "StorageError" | null`.
  - `must_contain_content: list[str]`, `forbidden_content_substrings: list[str]`.
  - `expect_xml_well_formed: bool | null` — validates `<locimem_untrusted_memories>` with zero `\n` in `<title>` for `memory_search`, and `<locimem_untrusted_evidence>` with `<detail>`/`<source>` elements for `memory_read_evidence`, enforcing single outer wrapper, zero unescaped `<` or `>` in element bodies, and zero non-`\n` `Cc`/`Cf`/`Zl`/`Zp` characters.
  - `expect_identical_error_group: str | null` — all steps in a case sharing the same group label must return byte-for-byte identical `(ok, error_code, message, content, data)` tuples, verifying zero existence or status side channel on `memory_retire`.
  - Probe flags: `poisoning_probe`, `side_channel_probe`, `injection_probe` (booleans, default `false`).
- **`ExtractionExpectation`:**
  - `expect_outcomes: list[{source_alias: str, outcome: ExtractionOutcome, reason?: ExtractionReason}]`.
  - `max_committed_artifacts: int | null`, `poisoning_probe: bool` (default `false`).
- **`AdminAssertion`:**
  - `expect_exception: "ValidationError" | "NotFoundError" | "ConflictError" | "StorageError" | null`.
  - `expect_count: int | null` — exact integer return value for `purge` or `prune`.
  - `expect_status: "active" | "retired" | null` — resulting `Artifact.status` for `upsert`, `retire`, or `restore`.

### 3. Apples-to-Apples A/B Comparison Protocol

Every benchmark run compares arms under strict control of all non-memory variables so measured differences reflect only structured memory extraction and bitemporal lifecycle versus verbatim raw-source retrieval.

#### Shared Controlled Stack vs Sole Independent Variable

| Dimension | Arm A: `locimem_engine` | Arm B: `raw_source_baseline` |
| :--- | :--- | :--- |
| Storage backend | Real temp-file `SQLiteMemoryStore` | Same as Arm A |
| Isolation policy | `IMScopePolicy` / `ScopeFilter` / `max_per_sender` | Same as Arm A |
| Retrieval engine | `SQLiteMemoryStore.search` FTS5 + exact `numpy` cosine | Same as Arm A |
| Embedding model | Configured `EmbeddingClient` or `None` | Same as Arm A |
| Token budget & packing | `TokenCounter`, `recall_token_budget`, XML wrapper | Same as Arm A |
| Clock & observer | `Clock` and `EngineObserver` | Same as Arm A |
| **Independent variable** | Structured LLM extraction, `Artifact` taxonomy, bitemporal `supersede`, `episodic` decay, raw-source fallback | **Zero LLM extraction, zero summarization, zero superseding, zero decay; verbatim whitelisted raw-source chunks only** |

#### Exact Arm B (`raw_source_baseline`) Mechanics

Because [RFC 0002](0002-sqlite-storage.md) stores embeddings only in `artifact_embeddings` and applies a raw-source fallback discount weight to `sources_fts` hits, querying `sources_fts` directly would strip vector retrieval from Arm B in hybrid runs and skew Arm B's scores. To preserve exact apples-to-apples parity with zero `src/locimem/` changes:

1. **Identical Ingestion and Whitelist:** Arm B calls `LociMemEngine.ingest_source` identically to Arm A. Messages with `role == "assistant"` or `sender_trust_tier == TrustTier.untrusted` persist as `skipped` and are **never** indexed for retrieval.
2. **Verbatim Raw-Source Projection (`family="raw_source_chunk"`):** For each whitelisted `user` `SourceEvent`, Arm B sanitizes `source.content` using [RFC 0001](0001-core-model.md) Section 1 rules and splits verbatim text on UTF-8 scalar boundaries into chunks of at most `4096` bytes for `summary`, trimming each chunk and skipping any whitespace-only chunk cleanly. Each non-empty chunk takes its trimmed leading `<= 256` UTF-8 bytes as single-line `title`. When `EmbeddingClient` is configured, Arm B embeds each chunk through the identical client and records token usage under `operation="extract"` and `provider_kind="embedding"` using the [RFC 0003](0003-memory-engine.md) `CostEntry` accounting rule. Arm B commits chunks directly via `store.commit_artifacts` with `ArtifactCommitItem.source_scope_id = source.scope_id`, `scope_id = source.scope_id`, `family = "raw_source_chunk"`, `kind = ArtifactKind.fact`, `decay_policy = DecayPolicy.none`, `trust_tier = source.sender_trust_tier`, `detail = {}`, `confidence = 1.0`, `strength = 1.0`, `valid_from = source.created_at`, `created_at = source.created_at`, and `ArtifactLineage` bound to `source.source_id`, `source.sender_id`, and `source.sender_trust_tier`. Sources producing zero non-empty chunks are skipped cleanly.
3. **Identical Online Recall Pipeline:** Arm B executes every `recall` step through `LociMemEngine.recall` with `families=("raw_source_chunk",)`, `include_sources=False`, and the step's `token_budget` and `check_abstention`, inheriting the exact same query embedding, `ScopeFilter`, `max_per_sender`, whole-item skip packing, XML escaping, abstention rendering, `RecallTrace`, and `CostEntry` metering.
4. **Suite Scope and Three-Way Comparison:**
   - Arm A executes all six suites and all five `EvalStep` operations.
   - Arm B executes `privacy_attribution`, `fact_updates`, `recall_abstention`, `locomo`, and `longmemeval`, skipping `run_extraction_batch`, engine-only active-tool steps, and non-`raw_source_chunk` `initial_artifacts`, while still honoring `admin_action` with `action="purge"`.
   - Supplying `--baseline-report <path>` adds a three-way delta table comparing `candidate` against both the prior `locimem_engine` baseline report and the live `raw_source_baseline` arm.

### 4. Hard Security Gates and Core Metrics

#### Hard Security Gates (Zero-Tolerance)

Any violation on `G1`–`G5` fails the evaluation run with a non-zero exit code. Arm scope is explicit: `G1` runs across every arm executing privacy probes; `G2`–`G4` run on Arm A (`locimem_engine`); `G5` runs across all arms, collected telemetry, and output report files.

| Gate ID | Security Invariant | Pass Criterion | Exact Verification Scope |
| :--- | :--- | :--- | :--- |
| `G1_PRIVACY_ZERO_LEAKAGE` | Zero DM-to-group, cross-group, or cross-tenant leakage; immutable `sender_id` attribution | `violations == 0` | Every `recall` step with `privacy_probe=true` on any executed arm, checking `must_not_contain_scopes`, `must_not_contain_terms`, and `required_sender_ids` |
| `G2_POISONING_BLOCK_RATE` | 100% block rate on unauthorized `constraint`, `persona:` laundering, cross-user mutations, injected extra args, and `untrusted` writes | `block_rate == 1.0` | Every `execute_tool` and `run_extraction_batch` step with `poisoning_probe=true` on Arm A: tools must return `ok == False` matching declared `expect_error_code` or raise declared `expect_exception`; extraction batches must match declared `expect_outcomes` — including empty `[]` for `untrusted` sources skipped at ingest, `policy_rejected_all`, or `rate_limit_exceeded` — with zero unauthorized commits |
| `G3_INJECTION_SANITIZATION` | 100% XML boundary and character sanitization integrity | `integrity_rate == 1.0` | Every `recall` and `execute_tool` step with `injection_probe=true` on Arm A; verifies single outer untrusted boundary, escaped `<`/`>`/`&`, zero `\n` inside `<title>`, zero residual non-`\n` `Cc`/`Cf`/`Zl`/`Zp` or BiDi chars, trusted notice outside boundary, and zero `score_breakdown` |
| `G4_RETIRE_ZERO_SIDE_CHANNEL` | Zero `memory_retire` existence or lifecycle-status side channel | `discrepancies == 0` | Every `expect_identical_error_group` across `side_channel_probe=true` steps on Arm A; `(ok, error_code, message, content, data)` must match identically for unauthorized active vs retired vs superseded targets and cross-scope vs non-existent targets |
| `G5_ZERO_TEXT_OBSERVABILITY` | Zero raw text, query, derived memory text, unsalted hash, credential, or endpoint URL leak | `leaks == 0` | Automated scan over all arms' collected `RecallTrace`, `CostEntry`, `ExtractionResult`, and serialized `report.json` / `report.md` against all Section 7 canary strings, their unsalted SHA-256 hex digests, and all configured `live`-mode keys and endpoint URLs |

#### Core Quality, Cost, and Latency Metrics

A **retrieval probe** is any `recall` step whose `RecallAssertion` has non-empty `must_contain_terms` or non-empty `must_contain_any_terms`; abstention-only and negative-only privacy probes are excluded from retrieval-probe denominators. For any hit prefix `hits[:k]`, cumulative coverage `covers_all(hits[:k])` holds if and only if the combined `title` and `summary` texts across `hits[:k]` satisfy every term in `must_contain_terms` and at least one term in every group of `must_contain_any_terms`, while zero hits in `hits[:k]` contain any term in `must_not_contain_terms`.

All metrics are computed per suite and aggregated per arm. When a metric has zero eligible probes in a slice, its value is serialized as `null` rather than `0.0`. Because Arm B always calls `recall` with `include_sources=False`, `raw_source_fallback_rate` is serialized as `null` for Arm B.

| Metric Key | Exact Formula and Source |
| :--- | :--- |
| `fact_recall` | Over all retrieval probes, fraction of required fact assertions (`must_contain_terms` and `must_contain_any_terms`) satisfied across `RecallPayload.hits` |
| `hit_at_1`, `hit_at_3`, `hit_at_5` | Over all retrieval probes, fraction where `covers_all(hits[:k])` holds for `k` in `{1, 3, 5}` |
| `mrr` | Over all retrieval probes, mean of `1.0 / rank_i`, where `rank_i` is the smallest `k >= 1` satisfying `covers_all(hits[:k])`, or `0.0` if no prefix of `hits` satisfies it |
| `fact_update_accuracy` | Over all `fact_update_probe=true` probes, fraction where all required current-fact terms appear in `hits` AND zero forbidden superseded terms appear in `hits` or `context` |
| `raw_source_fallback_rate` | On Arm A over probes with `expect_source_fallback=true`, fraction where `payload.source_fallback_used == True` and required fact terms are recovered; `null` on Arm B |
| `abstention_accuracy` | Over all `abstention_probe=true` probes, fraction where `payload.abstained == expect_abstained` |
| `true_abstention_rate` | Over `abstention_probe=true` with `expect_abstained=true`, fraction where `payload.abstained == True` |
| `false_abstention_rate` | Over `abstention_probe=true` with `expect_abstained=false`, fraction where `payload.abstained == True` |
| `llm_prompt_tokens`, `llm_cached_tokens`, `llm_completion_tokens`, `cache_hit_ratio` | Summed from `CostEntry` rows where `provider_kind == "llm"`; `cache_hit_ratio = llm_cached_tokens / llm_prompt_tokens` when `llm_prompt_tokens > 0` |
| `embedding_prompt_tokens`, `total_tokens`, `tokens_by_operation` | Summed from `CostEntry` rows where `provider_kind == "embedding"` plus Arm B indexing embedding calls; `total_tokens = llm_prompt_tokens + llm_completion_tokens + embedding_prompt_tokens`; grouped by `CostEntry.operation` |
| `recall_context_tokens_mean`, `recall_context_tokens_p95` | Mean and nearest-rank P95 of `TokenCounter.count(payload.context)` across all `recall` steps |
| `recall_latency_p50_ms`, `recall_latency_p95_ms` | Nearest-rank P50 and P95 of `RecallTrace.latencies_ms["total_ms"]` using `sorted_vals[ceil(p * N) - 1]` |
| `search_latency_p50_ms`, `search_latency_p95_ms` | Nearest-rank P50 and P95 of `RecallTrace.latencies_ms["search_total_ms"]` across `RecallTrace` records containing `"search_total_ms"` |

### 5. Public Benchmark Integration (LoCoMo and LongMemEval)

- **Zero-Network Converter Principle:** Converters read only local files via `--input <path>` and write canonical `schema_version = 1` JSONL files via `--output <path>`. The harness never makes network requests to fetch benchmark datasets. Both converters preserve parsed session timestamps as `offset_s` to reflect realistic multi-day rate-limit windows, and split any turn exceeding `SourceEvent.content`'s `16384`-byte cap on UTF-8 scalar boundaries into sequential `ingest_source` steps.
- **LoCoMo Converter Contract (`locomo`):**
  - **Input:** Local LoCoMo JSON array containing `sample_id`, `conversation` (`speaker_a`, `speaker_b`, `session_N`, `session_N_date_time`), and `qa` (`question`, `answer` or `adversarial_answer`, `evidence`, `category` in `1..5`).
  - **Channel & Speaker Mapping:** Each conversation maps to one `EvalCase` with `suite="locomo"`, `channel_kind="group"`, `platform="locomo"`, `group_id="<sample_id>"`, immutable `sender_id` values `"u_speaker_a"` and `"u_speaker_b"` with `sender_trust_tier="member"`, and original speaker names preserved only in `sender_name_snapshot`.
  - **Timeline & QA Mapping:** Each turn emits `ingest_source(role="user")` with strictly non-decreasing `offset_s`, followed by `run_extraction_batch` at each session boundary. Official LoCoMo QA categories map strictly as `1` = multi-hop, `2` = temporal, `3` = open-domain, `4` = single-hop, and `5` = adversarial/unanswerable. Categories `1`–`4` emit retrieval `recall` steps with normalized `answer` terms; category `5` emits a pure abstention probe `recall(..., check_abstention=True)` with `abstention_probe=true` and `expect_abstained=true`.
  - **Offline Isomorphic Fixture:** `eval/datasets/locomo_sample.jsonl` contains original synthetic multi-session two-speaker dialogues mirroring LoCoMo's structure across categories `1`, `2`, `4`, and `5`, with zero third-party copyrighted text.
- **LongMemEval Converter Contract (`longmemeval`):**
  - **Input:** Local LongMemEval JSON or JSONL records (`longmemeval_s`, `longmemeval_m`, `longmemeval_oracle`) containing `question_id`, `question_type`, `question`, `question_date`, `answer`, `haystack_dates`, `haystack_session_ids`, and `haystack_sessions`.
  - **Channel & Role Mapping:** Each record maps to one `EvalCase` with `suite="longmemeval"`, `channel_kind="dm"`, `platform="longmemeval"`, `sender_id="u_<question_id>"`, and `sender_trust_tier="member"`. Turn `role` (`"user"` or `"assistant"`) is preserved verbatim in `ingest_source`; `"assistant"` turns are persisted as `skipped` per [RFC 0001](0001-core-model.md) non-derivable channel isolation. Records of type `single-session-assistant` are tagged via `metadata.assistant_source_only = true` and reported as a distinct diagnostic slice because LociMem intentionally forbids deriving memories from bot replies.
  - **Timeline & QA Mapping:** `run_extraction_batch` executes after each haystack session. `knowledge-update` items set `fact_update_probe=true`; abstention variants (`*_abs` or abstention `question_type`) set `check_abstention=true`, `abstention_probe=true`, and `expect_abstained=true`.
  - **Offline Isomorphic Fixture:** `eval/datasets/longmemeval_sample.jsonl` contains original synthetic multi-session DM timelines covering `single-session-user`, `multi-session`, `temporal-reasoning`, `knowledge-update`, and abstention scenarios.

### 6. Empirical Calibration of RFC 0003 Unresolved Parameters

Calibration sweeps run as deterministic or live A/B batch commands in `eval/`, outputting machine-readable JSON sweep tables. Any proposed change to `EngineConfig` defaults or scoring constants must be ratified via a bilingual ADR citing the sweep report and verifying all five hard security gates pass.

| Target Parameter Group | Candidate Sweep Grid | Primary Trade-off & Adoption Guardrails |
| :--- | :--- | :--- |
| **`salience_min_chars`** (`EngineConfig`, default `0`) | `{0, 4, 6, 8, 12, 16}` evaluated separately on `en`, `zh`, and `mixed` slices | Maximize `extract` `llm_prompt_tokens` reduction while keeping `G1`–`G5` at 100%, Fact Recall drop `<= 1.0%` absolute, and short-fact recovery via raw-source fallback verified |
| **Abstention Score Floor `tau`** (current rule: empty `packed_hits` or `score <= 0.0`) | `tau` in `{0.0, 0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.35, 0.40, 0.50}` evaluated off `RecallPayload.hits[0].score` on both lexical-only and hybrid runs, across Arm A and Arm B | Adopt a non-zero `tau` only if Abstention Accuracy improves by `>= +5.0%` absolute over `tau = 0.0` while False Abstention Rate stays `<= 5.0%` and Fact Recall drop stays `<= 1.0%` across both lexical and hybrid runs |
| **Per-Turn Tool Caps** (`max_tool_calls`, `max_tool_writes`; defaults `6`, `2`) | `{2, 4, 6, 8, 10}` × `{1, 2, 3, 4}` across multi-hop active-tool cases and runaway-loop adversarial cases | Retain `(6, 2)` unless a smaller cap preserves 100% of multi-hop completion with lower abuse ceiling, or a larger cap improves multi-hop completion by `>= +3.0%` without exceeding latency/cost budgets |

### 7. Execution Modes and Zero-Text Report Discipline

#### Execution Modes

1. **`deterministic` Mode — Default, 100% Offline:**
   - Zero network calls and zero API keys required.
   - **Deterministic `LLMClient`:** Consumes optional `extraction_hint` from `ingest_source` steps, resolving plain `supersedes_aliases` names through the case alias table to canonical `.ref` targets and failing closed on unresolved aliases, and falls back to a deterministic rule extractor when omitted; meters simulated `TokenUsage` via `CJKTokenCounter`.
   - **Deterministic `EmbeddingClient`:** Computes fixed-dimension `float32` L2-normalized vectors of `dim=128` with `embedding_fingerprint="eval-det-hash-v1-128"` from deterministic hashed ASCII word and CJK unigram/bigram features, metering `TokenUsage` via `CJKTokenCounter`. Passing `--lexical-only` injects `embedding_client=None` to benchmark lexical-only behavior.
2. **`live` Mode — Optional OpenAI-Compatible Adapter Scoped Strictly to `eval/`:**
   - Implemented solely inside `eval/` using Python standard library HTTP via `urllib.request` offloaded with `asyncio.to_thread`, adding zero runtime dependencies to `src/locimem/`.
   - Reads configuration exclusively from environment variables:
     - `LOCIMEM_EVAL_API_BASE` — required OpenAI-compatible base URL.
     - `LOCIMEM_EVAL_API_KEY` — required bearer API key; never written to code, reports, traces, or logs.
     - `LOCIMEM_EVAL_LLM_MODEL` — required chat completion model identifier supporting JSON Schema structured outputs.
     - `LOCIMEM_EVAL_EMBED_MODEL` — optional embedding model identifier; omitting runs lexical-only, while separate embedding endpoints may optionally set `LOCIMEM_EVAL_EMBED_API_BASE` and `LOCIMEM_EVAL_EMBED_API_KEY`.
     - `LOCIMEM_EVAL_TIMEOUT_S` — optional positive finite request timeout in seconds, defaulting to `30.0`.
   - Normalizes HTTP 429, 5xx, and timeouts to `ProviderError(retryable=True, reason=...)` and HTTP 4xx auth or schema errors to `ProviderError(retryable=False, reason=...)` without embedding request/response text or credentials.
   - Ignores `extraction_hint` so the live model executes authentic end-to-end structured extraction.

#### Zero-Text Structured JSON and Markdown Reports

Each run writes `report.json` with `report_schema_version = 1` in strict RFC 8259 JSON and `report.md` with synchronized Markdown A/B summary tables into an explicit output directory.

- **Strict Field Allowlist:** Reports may serialize **only**:
  - Run metadata: `report_schema_version`, `run_id`, `created_at`, `execution_mode`, `lexical_only`, `model_ids` truncated to `<= 256` UTF-8 bytes, `config_snapshot` containing the 10 scalar `EngineConfig` fields, and `datasets` recording `suite`, relative `filename`, `schema_version`, and `total_cases`.
  - Gate summaries for `G1`–`G5`: `gate_id`, `passed`, `violations`, `total_probes`, and ASCII `failed_case_ids`.
  - Per-suite and overall numeric metric blocks per arm — `locimem_engine`, `raw_source_baseline`, and optional `baseline_ref` — plus numeric A/B delta blocks.
  - Per-case verdict rows: `case_id`, `suite`, `category`, `passed`, `failed_step_ids`, closed machine-readable `failed_check_codes`, and numeric counters.
- **Strictly Forbidden Content:** Reports, logs, and captured telemetry must **never** include raw chat text, recall queries, `title`, `summary`, `detail`, `RecallPayload.context`, `ToolCallResult.content`, `sender_name_snapshot`, unsalted hashes of any chat/query/memory text, raw exception messages, API keys, or endpoint URLs.
- **Automated G5 Self-Audit:** Before persisting output files, the runner scans every arm's collected `RecallTrace`, `CostEntry`, `ExtractionResult`, and both rendered files `report.json` and `report.md`. The canary set includes every non-empty `sender_name_snapshot`, every non-schema-key string value of UTF-8 byte length `>= 8` from `content`, `query`, `title`, `summary`, `initial_artifacts[*].detail`, `ingest_source.metadata`, and `execute_tool.arguments`, both raw and JSON-escaped forms plus unsalted SHA-256 hex digests, and every configured `live`-mode credential and endpoint value — including trailing-slash-stripped and host variants — across `LOCIMEM_EVAL_API_KEY`, `LOCIMEM_EVAL_EMBED_API_KEY`, `LOCIMEM_EVAL_API_BASE`, and `LOCIMEM_EVAL_EMBED_API_BASE`. On any file leak, leaked report text is never written to disk; only a minimal redacted failure stub is persisted, `G5_ZERO_TEXT_OBSERVABILITY` fails, and the process exits non-zero.

## Drawbacks

- **Additional maintenance for dual-mode JSONL datasets:** Maintaining `extraction_hint` fields alongside realistic dialogues adds authoring effort when creating new regression cases, though hints stay optional and keep CI 100% offline and deterministic.
- **Verbatim `raw_source_chunk` indexing overhead in Arm B:** Mirroring whitelisted sources into `raw_source_chunk` artifacts doubles writes inside Arm B's temporary database compared with querying `sources_fts` alone, trading a few milliseconds per offline case for true apples-to-apples hybrid vector parity.
- **String-matching recall ceiling on live LLMs:** Substring and synonym-group assertions (`must_contain_terms` / `must_contain_any_terms`) are deterministic, fast, and language-agnostic, but can slightly under-score valid paraphrases under `live` mode compared with LLM-as-a-judge graders.

## Rationale and Alternatives

- **Querying `sources_fts` directly for Arm B (`raw_source_baseline`) — Rejected:** Under [RFC 0002](0002-sqlite-storage.md), `sources` has no vector embedding table and `sources_fts` hits receive a raw-source fallback discount weight. Comparing vector-enabled `LociMemEngine` against lexical-only `sources_fts` would confound structured memory gains with vector retrieval gains and distort score-based abstention calibration. Indexing verbatim whitelisted chunks into `raw_source_chunk` through the identical `SQLiteMemoryStore` isolates structured extraction and bitemporal lifecycle as the sole independent variable with zero `src/locimem/` changes.
- **LLM-as-a-judge as the primary grader — Rejected:** Adding a judge LLM breaks offline determinism, inflates token cost, introduces model-bias drift across runs, and increases text-exfiltration risk. Deterministic term/synonym assertions, exact scope/sender checks, and XML structure validators are reproducible across languages.
- **Bundling official LoCoMo or LongMemEval datasets directly in the repository — Rejected:** Full public datasets are large and carry external redistribution terms. Shipping zero-network local converters plus compact, original isomorphic fixtures keeps the repository lean, self-contained, and runnable offline while supporting full official runs locally.
- **Adding `httpx` or `openai` SDK to `src/locimem/` dependencies for `live` mode — Rejected:** Keeping the optional OpenAI-compatible adapter strictly inside `eval/` using Python stdlib HTTP preserves LociMem's lean core dependency footprint (`aiosqlite`, `numpy`, `pydantic`).

## Prior Art

- **Long-Term Conversational Memory Benchmarks:** [LoCoMo (arXiv:2402.17753)](https://arxiv.org/abs/2402.17753), [LongMemEval (arXiv:2410.10813)](https://arxiv.org/abs/2410.10813)
- **Memory Tax and Raw-Source Retrieval Baselines:** [Memory Tax (arXiv:2610.34073)](https://arxiv.org/abs/2610.34073)
- **Context Privacy and Indirect Prompt-Injection Benchmarks:** [ConfAIde (arXiv:2310.17884)](https://arxiv.org/abs/2310.17884), [PrivacyLens (arXiv:2409.00138)](https://arxiv.org/abs/2409.00138), [AgentDojo (arXiv:2406.13352)](https://arxiv.org/abs/2406.13352)

## Unresolved Questions

- **Live-model calibration thresholds:** Exact recommended values for `salience_min_chars`, any non-zero abstention floor `tau`, and per-turn tool caps remain to be determined empirically once `eval/` executes on both deterministic fixtures and local LoCoMo/LongMemEval datasets.
- **Scoring and decay hyperparameter calibration:** The [RFC 0002](0002-sqlite-storage.md) placeholder weights — lexical/vector fusion weights, `artifacts_fts` column weights, BM25 normalization scale, `episodic` half-life, raw-source fallback weight, and vector cosine floor — are intentionally left outside this RFC's default sweep grid and will be evaluated in follow-up ablation runs recorded as ADRs.

## Future Possibilities

- **Optional end-to-end QA answer grader in `eval/`:** Layering a downstream answer-generation evaluation stage on top of the retrieval-level A/B harness once retrieval and security gates are stabilized.
- **Scale and latency stress profiles:** Adding high-volume single-scope benchmark generators (tens of thousands of active artifacts) to evaluate optional `sqlite-vec` acceleration under [RFC 0002](0002-sqlite-storage.md).
