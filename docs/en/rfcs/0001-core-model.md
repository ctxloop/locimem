English · [中文](../../zh/rfcs/0001-core-model.md)

# RFC 0001: Core Model and Isolation Protocols

- **Proposal Name**: `core_model`
- **Start Date**: `2027-01-01`
- **Status**: `Accepted`
- **RFC PR**: *(leave empty until opened)*
- **Tracking Issue**: *(optional)*

## Summary

This proposal defines the core domain model, multi-tenant four-quadrant privacy and write-authority isolation model, bitemporal memory lifecycle, cache-friendly recall payload, active agent tool authorization contracts, and coarse-grained pure-data protocols for **LociMem**, establishing the public architectural boundaries of an embedded IM long-term memory engine with zero chat-host coupling.

## Motivation

Long-term memory engines designed for single-user assistants commonly fail in IM group chats and direct messages in five ways:

1. **Cross-context privacy leakage:** The same user interacts with the bot in both direct messages and multiple group chats; prompt instructions alone cannot prevent DM facts from leaking into group replies.
2. **Multi-speaker attribution confusion:** Group members frequently change display names or share similar nicknames; keying personal memory by display name mixes speakers in interleaved conversations.
3. **Memory poisoning, flooding, and echo-chamber drift:** Untrusted group messages can inject persona overrides, forge another member's preferences, tamper with or retire authoritative group rules, or flood shared group memory with noise; storing bot replies as recallable factual sources causes hallucination loops, and naive summarization launders untrusted origins.
4. **Silent fact drift and memory tax:** Overwriting facts in place destroys historical timelines and prevents rollback of bad extractions; discarding raw-source retrieval loses fine details (the "memory tax").
5. **Host and storage coupling:** Passing bot framework objects or LLM callbacks into storage and retrieval locks core memory logic to one host and blocks backend replacement or cross-language portability.

This proposal establishes these invariants at the domain and protocol layer before implementing storage backends or host adapters.

## Guide-level Explanation

### Core Concepts

- **Tenant (`tenant_id`), Scope (`scope_id`), and Filter (`ScopeFilter`):** `tenant_id` (default `"default"`) and `scope_id` form the two-layer isolation boundary; `ScopeFilter` unifies exact scopes and literal prefixes across read authorization, rate limiting, and physical purge.
- **Raw Source (`SourceEvent`), Memory Artifact (`Artifact`), and Provenance (`ArtifactLineage`):** `SourceEvent` is stored physically apart from derived `Artifact` records; each `Artifact` is immutable at creation and evolves via single-transaction `superseded_by` into an acyclic N→1 forest; `ArtifactLineage` binds immutable `origin_sender_id`, `origin_trust_tier`, and optional `source_id`.
- **Trust Tier (`TrustTier`):** Ordered out-of-band authority tier `untrusted < member < scope_admin < system` supplied by host authentication and never inferred from message text.

### Four-Quadrant Scope Model

`IMScopePolicy` partitions memory into four closed scopes (full write and mutation matrices appear in Section 3):

- `persona:{persona_id}`: Read-only shared across sessions of the same persona; writable only by `system`.
- `group:{platform}:{group_id}`: Current group only; `constraint` requires same-group `scope_admin` or `system`; `member` may write `episodic` `fact` items and mutate only sole-authored `member` facts.
- `group:{platform}:{group_id}:user:{sender_id}`: Current group only, attributed by immutable `sender_id`; all tiers restricted to `fact` (online group writes normalize to `member`); same-group `scope_admin` may only soft-retire (never supersede) another user's `:user:` item.
- `dm:{platform}:{sender_id}`: Private to that user's DM; **never recalled into any group chat**; writable only in that DM or by `system`.

### Walkthrough Example

1. **Zero DM-to-group leakage:** Facts and sources stored in `dm:im:u_alice` are completely absent from `group:im:100`'s `read_filter`, making them unreachable at the storage query layer.
2. **Multi-speaker attribution and chained superseding:** When Alice changes her nickname and updates her city in group 100, one transaction inserts `M2`, sets `M1.superseded_by = M2`, and keeps `M1.status == "active"`, so Bob still recalls the latest fact attributed to immutable `sender_id="u_alice"`.
3. **Anti-poisoning and anti-flooding:** Member attempts to write `persona:`, group `constraint`, another user's `:user:`, or mutate others' facts are denied by `IMScopePolicy`; flooding is capped by pre-write rate limiting, `episodic` decay, and pre-truncation `max_per_sender`.
4. **Cache-friendly temporary injection and isolation:** Online recall returns `RecallPayload` wrapping items in an explicit untrusted-data boundary with escaped per-item tags for ephemeral turn injection without mutating the static system prefix; trusted `abstention_hint` renders outside the untrusted boundary.

### Three-Tier Deletion Semantics

| Tier | Operation / State | Trigger | Recall Behavior & Reversibility |
| :--- | :--- | :--- | :--- |
| **1. Fact superseding** | Atomically sets `superseded_by` on old `Artifact` (`status` stays `"active"`); inserts new `Artifact` in same transaction | Background extractor or authorized fact update / admin correction | Excluded from normal recall; preserved in immutable superseding chain for audit and append-only rollback |
| **2. Soft retirement** | Sets `Artifact.status="retired"` via `memory_retire` | Authorized active agent tool or privileged admin | Excluded from normal recall without modifying `superseded_by`; preserves artifact, lineage, and embedding; losslessly reversible via `restore_artifact` |
| **3. Physical purge (Scope-level)** | Resolves boundary via `ScopePolicy.purge_filter` then calls `purge_scopes` | **Privileged admin API or CLI only; never exposed to LLM** | Irreversibly hard-deletes all matching memories and sources in one transaction (group purge includes `group:...:user:` prefix) |

## Reference-level Explanation

### 1. Identifiers, Canonical Scope Grammar, and Cross-Language Value Invariants

- **UUIDv7 Primary Keys:** All persistent primary keys—`source_id`, `artifact_id`, and `trace_id`—**must** be RFC 9562 UUIDv7 encoded as 36-character lowercase hyphenated UTF-8 strings (e.g., `"0194f0a2-7b1c-7000-8000-000000000001"`). Boundaries strictly reject uppercase or non-v7 inputs; generation must be monotonic within the same millisecond so lexicographical order matches creation order across languages.
- **No Internal Row IDs:** Internal storage row numbers (such as `rowid`) must **never** appear in public models, signatures, logs, or business foreign keys.
- **Timezone-Aware UTC Timestamps:** All timestamps crossing public APIs and storage interfaces must be timezone-aware UTC with at least microsecond (µs) precision; naive datetimes are rejected and valid non-UTC offsets are normalized to UTC.
- **Strict JSON, Finite Floats, and Vector Invariants:**
  - Values crossing public API and storage boundaries must be restricted to basic scalars, structured boundary models, RFC 8259 strict UTF-8 JSON containers, or little-endian L2-normalized `float32` vectors; language-specific serialization formats are forbidden.
  - JSON containers (`metadata`, `detail`, `StructuredLLMResponse.data`) forbid `NaN`, `Infinity`, and lone UTF-16 surrogates; all boundary `float` fields must be finite.
  - Vector byte strings must be non-empty, have length divisible by `4`, contain only finite values, and satisfy `|norm - 1.0| <= 1e-3` computed in `float64` (rejecting zero vectors and subnormal underflow). Vectors sharing an `embedding_fingerprint` must have identical byte length, and retrieval must validate both fingerprint and dimension match.
- **String Ordering, Character Sets, and UTF-8 Byte Caps:**
  - Exact comparisons and sorting use case-sensitive raw UTF-8 byte order without Unicode NFC/NFD normalization.
  - `tenant_id`, `platform`, `persona_id`, `group_id`, and `sender_id` must be non-empty and free of control characters (`Cc`, including NUL), Unicode format/BiDi characters (`Cf`), whitespace-only values, or leading/trailing whitespace.
  - Identifier UTF-8 byte caps: `tenant_id <= 64`, `platform <= 32`, `persona_id` / `group_id` / `sender_id <= 128` each, encoded `scope_id` / `scope_prefix <= 512`, `family <= 64`, `embedding_fingerprint <= 256`.
  - Text UTF-8 byte caps: `SourceEvent.content <= 16384`, `title <= 256`, `summary <= 4096`.
  - Syntax patterns: `platform` matches `^[a-z][a-z0-9_-]*$`; `family` matches `^[a-z][a-z0-9_]*$`.
- **Canonical Dual Scope Grammar and Round-Trip Validation:**
  - When assembling any `scope_id` or `scope_prefix`, all UTF-8 bytes outside RFC 3986 unreserved characters `[A-Za-z0-9._~-]` must be uppercase percent-encoded (`%XX`).
  - Standalone identifier fields—`tenant_id`, `sender_id`, and `origin_sender_id`—always store raw unencoded UTF-8; percent-encoding applies only to `scope_id`, `scope_prefix`, and LLM-facing attribution metadata.
  - Three canonical grammars: (1) `segment` decodes to valid non-empty UTF-8 and re-encodes identically byte-for-byte; (2) `scope_id = segment *(":" segment)` with no empty segments or leading/trailing `:`; (3) `scope_prefix = segment *(":" segment) ":"` which satisfies `scope_id` after stripping the trailing `:`.
- **External References and Text Sanitization:**
  - `"source"` and `"all"` are reserved `family` names. Derived memories use `FAMILY/ID` with core family `"atomic_memory"`; raw-source hits use `source/{source_id}`.
  - `title` collapses all line breaks `\r\n`, `\r`, `\n`, `U+2028`, and `U+2029` to spaces and strips `Cc`/`Cf`/zero-width characters; `summary` normalizes non-`\n` line breaks to `\n` and strips other non-`\n` `Cc`/`Cf`/zero-width characters.

### 2. Core Domain Models

All public boundary models enforce strict validation and forbid unknown fields:

- **`TrustTier`:** Ordered authority enum `untrusted < member < scope_admin < system`, supplied by the host from platform authentication and never inferred from message content.
- **`DecayPolicy`:** `none` or `episodic`, determined purely by rule: all `"constraint"` artifacts and all `persona:{persona_id}` artifacts use `none`; all other `"fact"` artifacts use `episodic`. Decay only lowers ranking weight and never physically deletes records.
- **`ArtifactKind`:** Closed global governance enum `"fact"` or `"constraint"` governing write thresholds and decay policy.
- **`ArtifactStatus`:** `active` or `retired`. Fact obsoletion is represented solely by `Artifact.superseded_by`.
- **`ProcessedState`:** `pending`, `processed`, `skipped`, or `failed`.
- **`SourceEvent`:** (Immutable raw chat input record)
  - `source_id: str` — UUIDv7 identifier.
  - `tenant_id: str` — Tenant boundary, default `"default"`.
  - `scope_id: str` — Channel source boundary scope (`group:{platform}:{group_id}` or `dm:{platform}:{sender_id}`).
  - `sender_id: str` — Immutable raw speaker identifier (unencoded).
  - `sender_name_snapshot: str | None` — Display-name snapshot at ingest for internal display only.
  - `sender_trust_tier: TrustTier` — Caller-supplied chat speaker trust tier (forbids `TrustTier.system`).
  - `role: str` — `"user"` or `"assistant"`.
  - `content: str` — Non-empty after trimming, at most 16384 UTF-8 bytes.
  - `metadata: dict[str, Any]` — Strict UTF-8 JSON object.
  - `processed_state: ProcessedState` — Extraction state, default `"pending"`.
  - `created_at: datetime` — Timezone-aware UTC creation timestamp.
- **`Artifact`:** Flat immutable derived memory entity; content, authority, and scope fields never mutate, and only lifecycle status, `superseded_by`, and explicit access reinforcement fields update atomically.
  - `artifact_id: str`, `tenant_id: str`, `scope_id: str`, `family: str`, `kind: ArtifactKind`
  - `title: str` (`<= 256` bytes, single-line), `summary: str` (`<= 4096` bytes, `\n` allowed), `detail: dict[str, Any]` (strict JSON, expanded on demand)
  - `valid_from: datetime` — defaults to triggering source `created_at` for extractions or `created_at` for sourceless writes when no explicit business time is stated; `superseded_by: str | None` — sole persistent N→1 superseding edge whose superseding instant is the successor's `created_at`.
  - `confidence: float` (`[0.0, 1.0]`), `strength: float` (`> 0.0`), `last_accessed_at: datetime | None`
  - `status: ArtifactStatus`, `decay_policy: DecayPolicy`, `trust_tier: TrustTier` (`> TrustTier.untrusted`), `created_at: datetime`
  - **Lifecycle invariants:** (1) cannot be both `status == "retired"` and `superseded_by is not None`; (2) `superseded_by` must not equal `artifact_id`.
  - **Initial-state invariants:** `status == "active"`, `superseded_by is None`, `last_accessed_at is None`.
- **`ArtifactLineage`:** Four-field public provenance and attribution link.
  - `artifact_id: str` — Owning artifact UUIDv7.
  - `source_id: str | None` — Optional evidence `SourceEvent` UUIDv7; required when extracted from or triggered by chat messages, and `None` for direct tool or `system` writes without a triggering chat message.
  - `origin_sender_id: str` — Required non-empty unencoded immutable speaker identifier; operator identifier for `system` writes.
  - `origin_trust_tier: TrustTier` — Origin authority tier, **strictly `> TrustTier.untrusted`**.
  - **Provenance and anti-laundering invariants:**
    1. Persisted lineage rows inherit the owning `Artifact`'s `(tenant_id, scope_id)`. Within an `ArtifactCommitItem`, non-null `source_id` values must be unique, and sourceless entries (`source_id is None`) must have unique `origin_sender_id` values.
    2. Whenever `source_id` is non-null, storage commit enforces that `source` exists, satisfies the whitelist `role == "user"` and `sender_trust_tier > TrustTier.untrusted`, satisfies `source.scope_id == source_scope_id`, and matches `origin_sender_id == source.sender_id` and `origin_trust_tier == source.sender_trust_tier`.
    3. Every write unconditionally enforces `artifact.trust_tier <= min(l.origin_trust_tier)`.

**Non-Derivable Channel Isolation Invariants:**
1. Raw-source FTS projection, `list_pending_sources`, raw-source fallback retrieval, and `ArtifactLineage.source_id` share one whitelist: `role == "user"` and `sender_trust_tier > TrustTier.untrusted`.
2. `role == "assistant"` replies and `sender_trust_tier == TrustTier.untrusted` messages may be persisted via `append_source` for auditing and replay, but must be forced to `processed_state="skipped"` and must **never** enter raw-source FTS, `list_pending_sources`, raw-source fallback, `get_evidence("source/{source_id}")`, or `ArtifactLineage.source_id`.

### 3. `ScopePolicy` and `IMScopePolicy` Contract

All `"dm:"`, `"group:"`, and `"persona:"` construction and authorization logic is encapsulated behind a single coarse-grained protocol `ScopePolicy[Ctx]`, implemented for IM by `IMScopePolicy` bound to `IMAccessContext`.

**Policy Boundary Types:**

- **`IMAccessContext`:** `tenant_id` (default `"default"`), `channel_kind` (`"group"` / `"dm"` / `"system"`), `platform` (required for `group`/`dm`, optional for `system`), `persona_id` (default `"default"`, `None` for extraction contexts reconstructed from sources; isolates read-only `persona:` memory within a tenant), `group_id` (required only for `group`, must be `None` otherwise), `sender_id` (raw unencoded), `sender_trust_tier`.
- **`ScopeFilter`:** `tenant_id`, `exact_scopes: tuple[str, ...]`, `scope_prefixes: tuple[str, ...]`; at least one must be non-empty, and prefixes must use literal byte-prefix matching.
- **`MutationAction`:** `"supersede"` or `"retire"`.
- **`ArtifactMutationTarget`:** `tenant_id`, `scope_id`, `kind`, `trust_tier`, `origin_sender_ids` (deduplicated, ascending UTF-8 non-empty tuple).
- **`WriteDecision`:** `allowed`, `effective_trust_tier`, `effective_decay_policy`, `reason`; both effective fields are `None` when `allowed=False` or `action == "retire"`.

**`ScopePolicy[Ctx]` Operations:**

| Operation | Inputs | Output | Contract Semantics |
| :--- | :--- | :--- | :--- |
| `read_filter` | `ctx: Ctx` | `ScopeFilter` | Resolves an online session context to exact scopes and literal prefixes; `IMScopePolicy` rejects `channel_kind="system"` or `persona_id is None` with `ValidationError` |
| `extraction_filter` | `ctx: Ctx` | `ScopeFilter` | Returns a single-channel `ScopeFilter` for extraction deduplication recall covering only the current group or DM write domain, never `persona:` or cross-channel `dm:`; rejects `system` and `untrusted` |
| `purge_filter` | `tenant_id: str`, `scope_id: str` | `ScopeFilter` | Resolves a privileged purge target to a complete source boundary, with group purges covering `group:{p}:{G}` and prefix `group:{p}:{G}:user:`; rejects non-four-quadrant scopes or standalone `:user:` purge |
| `channel_scope` | `ctx: Ctx` | `str` | Builds the canonical raw-source channel `scope_id`, namely `group:{p}:{G}` or `dm:{p}:{self}`; rejects `channel_kind="system"` |
| `write_scope` | `ctx: Ctx`, `visibility: Literal["self", "shared"]` | `str` | Maps online tool `visibility` to canonical `scope_id`; `"shared"` in DM, unknown values, or `system` channel raise `ValidationError` |
| `context_from_source` | `source: SourceEvent` | `Ctx` | Reconstructs an extraction context with `persona_id=None` from a valid channel (`group` / `dm`) `role == "user"` non-`untrusted` source; invalid source raises `ValidationError` |
| `authorize_write` | `ctx: Ctx`, `scope_id: str`, `kind: ArtifactKind` | `WriteDecision` | Evaluates same-channel and `TrustTier` authority for creating a new artifact, returning effective trust tier and deterministic decay policy; invalid `kind` raises `ValidationError` |
| `authorize_mutation` | `ctx: Ctx`, `target: ArtifactMutationTarget`, `action: MutationAction`, `new_kind: ArtifactKind \| None = None` | `WriteDecision` | Checks tenant match first, then validates channel boundary, target trust tier, and authorship, supporting optional `new_kind` upgrades on `supersede`, for chained superseding or `memory_retire` |

**Same-Channel × `TrustTier` Write Authority Matrix (allowed cells receive `effective_decay_policy` per Section 2):**

| Channel | `TrustTier` | `persona:{persona_id}` | Current `group:{p}:{G}` `constraint` | Current `group:{p}:{G}` `fact` | Current `group:{p}:{G}:user:{self}` | Other `user:{other}` or `G2` | Own `dm:{p}:{self}` | Other `dm:` |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `group` `G` | `untrusted` | No | No | No | No | No | No | No |
| `group` `G` | `member` | No | No | Yes: `member` | `fact` only (`member`) | No | **No** | No |
| `group` `G` | `scope_admin` | **No** | **Yes: group `G` only** | Yes: `scope_admin` | **`fact` only (normalized to `member`)** | No | **No** | No |
| `dm` | `untrusted` | No | No | No | No | No | No | No |
| `dm` | `member` | No | **No** | **No** | **No** | No | Yes (`fact` / `constraint`) | No |
| `system` | `system` | **Yes** | Yes | Yes | **`fact` only (normalized to `member`)** | Yes (`:user:` `fact` only, `member`) | Yes (normalized to `member`) | Yes (normalized to `member`) |

**`IMScopePolicy` Fail-Closed Invariants:**

1. **Closed four-quadrant grammar and channel pairing:**
   - Valid `scope_id` values follow the closed grammar `persona:<seg>`, `dm:<seg>:<seg>`, `group:<seg>:<seg>`, and `group:<seg>:<seg>:user:<seg>`.
   - `system` requires `TrustTier.system` and `group_id is None`; `group` forbids `system` and requires `platform`/`group_id`; `dm` allows only `untrusted`/`member` and requires `group_id is None`.
   - Invalid `IMAccessContext` or resolver inputs raise `ValidationError`; unauthorized targets under a valid context return `WriteDecision(allowed=False)` from `authorize_write` or `authorize_mutation`.
2. **Online and extraction read isolation:** Group `read_filter` authorizes only `persona:{persona_id}`, `group:{p}:{G}`, and prefix `group:{p}:{G}:user:` (never any `dm:`); DM authorizes only `persona:{persona_id}` and `dm:{p}:{self}`. Each background extraction runs within one channel `scope_id`, reconstructing `ctx` via `context_from_source(source)` and recalling only via `extraction_filter(ctx)`.
3. **Origin-channel binding and `:user:` rules:** Groups never write `dm:` or other groups; DMs never write any `group:`. All roles including `system` are restricted to `fact` in `:user:`, and online group writes to `:user:{self}` normalize to `TrustTier.member` to prevent self-lockout if an admin loses privileges.
4. **Cross-group persona protection:** Writing `persona:{persona_id}` requires `channel_kind="system"` with `TrustTier.system`.
5. **Target- and action-aware mutation authority:** `authorize_mutation` checks `ctx.tenant_id == target.tenant_id` and `ctx.sender_trust_tier >= target.trust_tier`:
   - `action == "supersede"`: also passes `authorize_write`; in `group:{p}:{G}`, `member` may supersede only sole-authored `member` `fact` items where `origin_sender_ids == (ctx.sender_id,)`; `scope_admin` cannot supersede another user's `:user:{other}`; `system` edits preserve `member` on `dm:`/`:user:` and normalize group `member`/`scope_admin` edits to `scope_admin` to prevent admin lockout.
   - `action == "retire"`: follows same-channel and authorship baselines, and additionally allows same-group `scope_admin` to reversibly retire another member's `member`-tier `:user:{other}` item, while still forbidding `system`, cross-group, `dm:`, and `persona:` targets.
6. **Mandatory post-extraction and tool authorization with speaker binding:** Every create or mutation must pass `IMScopePolicy`; never trust LLM-supplied `scope_id` or `trust_tier`. Non-`system` writes referencing `source_id` must satisfy `source.scope_id == channel_scope(ctx)`; personal-scope writes (`:user:{self}` or `dm:`) require all `origin_sender_id == ctx.sender_id`; shared-group writes require `ctx.sender_id` to appear in `ArtifactLineage`.
7. **Zero-exception anti-laundering:** Every write enforces `artifact.trust_tier <= min(l.origin_trust_tier)`; if truncation drops below the target's minimum threshold, reject the write. When an admin adopts a member's rule proposal, the new `constraint` links only to the admin's own decision message.

### 4. Lifecycle, Anti-Flooding, and Cleanup Invariants

- **Normal Recall and Bitemporal Evolution:** Only artifacts with `status == "active"` and `superseded_by is None` enter normal recall; updates, corrections, N→1 merges, and rollbacks atomically set `superseded_by` via `commit_artifacts`, raising `ConflictError` on precondition mismatch rather than silently overwriting.
- **No Passive Reinforcement:** Online `recall` and `memory_search` must **never** update `strength` or `last_accessed_at`. Only non-`untrusted` callers expanding active non-superseded artifacts via `memory_read_evidence` trigger `record_explicit_access`; group self-reads on `member` items are skipped, and concurrent `last_accessed_at` keeps the max timestamp.
- **Two-Layer Group Anti-Flooding:** (1) Before `member` writes, check `count_recent_writes(..., trust_tier=TrustTier.member)` across the combined group + `:user:{self}` `ScopeFilter`; (2) enforce `episodic` decay on group `member` facts and apply pre-truncation `max_per_sender` in group searches (`scope_admin`/`system` exempt).
- **Extraction States and Cleanup Invariants:** `SourceEvent.processed_state` transitions across `pending` / `skipped` / `processed` / `failed`, with task cancellation propagating verbatim and never flipping a source to `failed`; `prune_unreferenced_sources` deletes only expired terminal sources unreferenced tenant-wide; `purge_scopes` hard-deletes complete boundaries child-before-parent in one transaction (rejecting incomplete filters with `ValidationError`); per-method rules appear in Section 5.

### 5. Coarse-Grained Pure-Data Interfaces

Storage, search, and model providers sit behind coarse-grained async pure-data interfaces (only `TokenCounter.count` and `Clock.now` are synchronous). Storage and search never accept host objects or LLM callbacks, and never read wall-clock time directly.

#### Unified Domain Error Contract

| Exception / Convention | Trigger Conditions | Caller Semantics |
| :--- | :--- | :--- |
| **`ValidationError`** | Any boundary input, vector norm/dimension, lineage whitelist, anti-laundering, state legality, or complete `purge_scopes` boundary violation from Sections 1–4 or method contracts | Non-retryable failure |
| **`NotFoundError`** | Targeted write/transition artifact missing in `(tenant_id, scope_id)` (`supersedes`, `retire_artifact`, `restore_artifact`) | Missing target, do not retry |
| **`ConflictError`** | Primary-key collision (duplicate `source_id` / `artifact_id`) or lifecycle state precondition conflict | Re-read and retry or abort |
| **`StorageError`** | Storage/search infrastructure failure carrying `retryable: bool` and machine-readable `reason`; raw driver exceptions must never escape | Fail-Closed or bounded retry |
| **`ProviderError`** | `LLMClient` / `EmbeddingClient` failure carrying `retryable: bool` and `reason` | Controlled degradation or `failed` |
| **Side-channel-free `None` / no-op** | `get_artifact` returns `None` when absent or unauthorized; `get_evidence` returns `None` for absent, unauthorized, or malformed `ref`; `update_source_state` is a no-op if concurrently purged | Avoid cross-scope probing and purge races |

Host runtime task cancellation signals must propagate untouched and never be wrapped as `StorageError` or `ProviderError`.

#### Shared Boundary Models

- **`UpdateSourceStateRequest`:** `tenant_id`, `scope_id`, `source_id`, `processed_state`.
- **`ExplicitAccessRequest`:** `tenant_id`, `scope_id`, `artifact_id`, `accessed_at` (UTC), `strength_delta` (`> 0.0`), `max_strength` (optional `> 0.0`).
- **`ArtifactState`:** `artifact`, `origin_sender_ids` (deduplicated ascending UTF-8 non-empty tuple).
- **`EmbeddingPayload`:** `vector` (valid little-endian L2-normalized `float32` bytes), `embedding_fingerprint` (non-empty model+dimension token, `<= 256` bytes).
- **`ArtifactCommitItem`:** Initial-state `artifact`; non-empty `lineages` with unique non-null `source_id`, unique sourceless `origin_sender_id`, and `artifact.trust_tier <= min(l.origin_trust_tier)`; optional unique `supersedes: tuple[str, ...]`; `embedding: EmbeddingPayload | None`; and `source_scope_id: str | None`, required if and only if any `lineage.source_id` is non-null and `None` otherwise.
- **`CommitArtifactsRequest`:** `tenant_id`, `items`, and optional deduplicated `mark_sources_processed: tuple[str, ...]`; `items` is non-empty with distinct `artifact_id`s, non-conflicting and non-intra-batch `supersedes`, and consistent vector dimensions per fingerprint; `mark_sources_processed` flips whitelisted chat sources to `processed` in the same transaction.
- **`EvidenceRecord`:** `record_type` (`"artifact"` / `"source"`), `ref`, `scope_id`, `family`, `artifact_kind`, `trust_tier`, `origin_sender_ids`, `status`, `valid_from`, `superseded_by`, `created_at`, `detail`, and `sources`; `sources` is deduplicated, sorted by `(created_at ASC, source_id ASC)`, and excludes `assistant`/`untrusted`.
- **`SearchRequest`:** `scope_filter: ScopeFilter`, `now: datetime` (UTC), `query: str`, `query_embedding: EmbeddingPayload | None`, `families: tuple[str, ...] | None` (non-empty, filters artifacts only), `limit: int` (`>= 1`), `include_sources: bool`, `max_per_sender: int | None` (`>= 1`).
- **`SearchHit`:** `record_type`, `ref`, `scope_id`, `family`, `artifact_kind`, `origin_sender_ids`, `trust_tier`, `title`, `summary`, `score`, `score_breakdown`, `valid_from`, `created_at`.
- **`SearchResponse`:** `hits`, `total_candidates` (`>= len(hits) + capped_hits`), `capped_hits`, `latencies_ms`; `hits` is ordered by `(-score, ref)` UTF-8 ASC.
- **`TokenUsage`:** `prompt_tokens`, `cached_tokens` (`<= prompt_tokens`), `completion_tokens`.
- **`EmbeddingResponse`:** `model_id`, `vectors` (non-empty equal-length valid vectors), `embedding_fingerprint`, `usage: TokenUsage | None`.
- **`StructuredLLMResponse`:** `model_id`, `data` (strict JSON object), `usage: TokenUsage | None`.

#### `MemoryStore`

One concrete storage backend implements both `MemoryStore` and `SearchIndex`; LLM-facing tool registration must never expose privileged operations `restore_artifact`, `prune_unreferenced_sources`, or `purge_scopes`.

| Operation | Inputs | Output | Contract Semantics |
| :--- | :--- | :--- | :--- |
| `append_source` | `source: SourceEvent` | `None` | Atomically persists a chat `SourceEvent` (duplicate `source_id` raises `ConflictError`); forces `processed_state="skipped"` for `role == "assistant"` or `sender_trust_tier == TrustTier.untrusted`; indexes raw FTS only when `role == "user"` and `sender_trust_tier > TrustTier.untrusted` |
| `get_artifact` | `scope_filter: ScopeFilter`, `artifact_id: str` | `ArtifactState \| None` | Malformed `artifact_id` raises `ValidationError`; returns artifact state and attribution within `ScopeFilter`, or `None` when absent/unauthorized |
| `count_recent_writes` | `scope_filter: ScopeFilter`, `origin_sender_id: str`, `since: datetime`, `trust_tier: TrustTier \| None = None` | `int` | Counts distinct `artifact_id` matching `scope_filter`, `created_at >= since`, lineage `origin_sender_id`, and optional `trust_tier` (regardless of `status` or `superseded_by`) |
| `commit_artifacts` | `request: CommitArtifactsRequest` | `list[Artifact]` | Single-transaction atomic batch commit: (1) validates `lineages` whitelist, attribution, and zero-exception anti-laundering per Section 2; (2) validates all `supersedes` in same `(tenant_id, scope_id, family)`, active non-superseded, non-decreasing time, and atomically sets `superseded_by`; (3) writes new `Artifact`, lineage, fingerprint-consistent embeddings, and FTS; (4) validates and marks `mark_sources_processed` as `processed` |
| `get_evidence` | `scope_filter: ScopeFilter`, `ref: str` | `EvidenceRecord \| None` | For `FAMILY/ID`, checks `FAMILY == Artifact.family` and returns lossless detail plus `ScopeFilter`-filtered whitelisted `user` sources; for `source/{source_id}`, allows only whitelisted `user` sources; absent, unauthorized, or malformed `ref` returns `None` |
| `record_explicit_access` | `request: ExplicitAccessRequest` | `None` | Pure mechanical reinforcement primitive: for active non-superseded target, advances `last_accessed_at` (monotonic max) and increments `strength` by `strength_delta` capped by `max_strength`; no-op otherwise |
| `retire_artifact` | `tenant_id: str`, `scope_id: str`, `artifact_id: str` | `Artifact` | Atomically soft-retires an active non-superseded artifact (`status="retired"`), preserving `superseded_by`, lineage, and embeddings |
| `list_pending_sources` | `tenant_id: str`, `limit: int`, `scope_id: str \| None = None` | `list[SourceEvent]` | Returns up to `limit` whitelisted pending `user` sources in `tenant_id` (optionally scoped to one `scope_id`), ordered by `(created_at ASC, source_id ASC)` |
| `update_source_state` | `request: UpdateSourceStateRequest` | `None` | Atomically updates `processed_state` for `(tenant_id, scope_id, source_id)`; forbids moving `assistant`/`untrusted` off `"skipped"`; no-op if concurrently purged |
| `restore_artifact` | `tenant_id: str`, `scope_id: str`, `artifact_id: str` | `Artifact` | Privileged atomic transition restoring `"retired"` back to `"active"` |
| `prune_unreferenced_sources` | `tenant_id: str`, `scope_id: str`, `older_than: datetime` | `int` | Privileged atomic deletion of expired terminal sources in `(tenant_id, scope_id)` unreferenced by any `ArtifactLineage` across `tenant_id`; returns deleted count |
| `purge_scopes` | `scope_filter: ScopeFilter` | `int` | Privileged child-before-parent hard delete of all records matching a complete `ScopeFilter` (raises `ValidationError` if external lineage references remain), returns total hard-deleted `artifacts + sources` count |

#### `SearchIndex`

| Operation | Inputs | Output | Contract Semantics |
| :--- | :--- | :--- | :--- |
| `search` | `request: SearchRequest` | `SearchResponse` | Single coarse-grained hybrid search: (1) filters by `ScopeFilter`, active non-invalidated state (whitelisted `user` for raw sources), and `request.now`, scores and deduplicates by `ref` into `total_candidates` (vector mismatch gracefully falls back to lexical; query safely escaped); (2) deterministically sorts by `(-score, ref)` UTF-8 ASC; (3) applies optional `max_per_sender` on `member` hits (`capped_hits`); (4) truncates at `limit`. Blank `query` with `query_embedding=None` returns empty |

`MemoryStore` and `SearchIndex` are read/write facets of the same transactional storage backend; every committed write is immediately visible to subsequent searches.

#### Caller-Injected Model, Counter, and Clock Interfaces

| Interface & Operation | Inputs | Output | Contract Semantics |
| :--- | :--- | :--- | :--- |
| `EmbeddingClient.embed` | `texts: Sequence[str]` | `EmbeddingResponse` | Async batch generation of little-endian L2-normalized `float32` vectors returning `model_id`, equal-length vectors, `embedding_fingerprint`, and optional `TokenUsage` |
| `LLMClient.generate_structured` | `messages: Sequence[Mapping[str, Any]]`, `output_schema: Mapping[str, Any]` | `StructuredLLMResponse` | Async structured generation returning `model_id`, strict JSON `data`, and optional `TokenUsage`; `messages` follow `{"role": "system" \| "user" \| "assistant", "content": str}`, and `output_schema` is a JSON Schema mapping |
| `TokenCounter.count` | `text: str` | `int` | Optional sync pure function (`>= 0`, `count("") == 0`); default built-in zero-dependency CJK-aware estimator weighting 7 closed CJK/fullwidth ranges `U+3000..U+303F`, `U+3040..U+309F`, `U+30A0..U+30FF`, `U+3400..U+4DBF`, `U+4E00..U+9FFF`, `U+AC00..U+D7AF`, `U+FF00..U+FFEF` at `1.5` and others at `0.25`, rounded up |
| `Clock.now` | none | `datetime` | Optional sync clock returning timezone-aware UTC datetime; default process-local monotonic non-decreasing UTC clock |

`GraphStore` and `ExternalKnowledgeSource` are reserved coarse-grained slots for future proposals.

### 6. Online `RecallPayload` and Active Tool Boundary Contracts

- **`RecallPayload`:**
  - `hits: list[SearchHit]` — Deterministically sorted, budget-bounded recalled hits.
  - `context: str` — Host-agnostic temporary-channel block that never mutates the static system prompt prefix and omits internal `score_breakdown`; empty string `""` when `hits` is empty and `abstention_hint is None`; only the trusted `abstention_hint` outside any untrusted block when `abstention_hint` is set and `hits` is empty.
  - `abstention_hint: str | None` and read-only derived `abstained: bool` — `abstained` equals `abstention_hint is not None`.
  - `source_fallback_used: bool` — Read-only derived flag equivalent to whether any hit has `record_type == "source"`.
  - `trace_id: str` — UUIDv7 correlation identifier.
- **Prompt-Injection Isolation Invariants:**
  1. `RecallPayload.context` and LLM-facing tool outputs must wrap recalled items and evidence inside an explicit untrusted-data boundary with escaped per-item tags, escaping `&`/`<`/`>` and stripping control/BiDi characters.
  2. Trusted `abstention_hint` always renders outside the untrusted-data boundary.
  3. LLM-facing attribution metadata percent-encodes (`%XX`) `origin_sender_ids` to prevent attribute breakout; `memory_read_evidence` never forwards `SourceEvent.metadata` and enforces per-item and total length caps.
  - *Non-frozen reference conventions:* Exact XML tag/attribute names, whole-item `token_budget` skipping, and default tool `limit` values are non-frozen and evolve in the orchestration layer via offline `eval/`, e.g., `<memory_item ref="..." scope="..." senders="..." tier="...">`.
- **Online and Active Tool Isolation Red Lines:**
  - Out-of-band host bindings (`ctx: IMAccessContext` and optional `trigger_source_id`) must **never** enter LLM Tool Schemas.
  - Privileged admin primitives (`system` maintenance, `restore_artifact`, `purge_scopes`, and `prune_unreferenced_sources`) must never be exposed to LLMs.
  - Invalid host bindings raise `ValidationError` while bad LLM arguments return structured errors; full orchestration and schema details for the four active tools (`memory_search`, `memory_read_evidence`, `memory_remember`, and `memory_retire`) are defined by the upper engine orchestration layer.

### 7. Fail-Closed Red Lines and Controlled Degradation

- **Strict Fail-Closed:** `ScopePolicy` resolution or authorization errors reject immediately without widening `ScopeFilter`; `StorageError` on write/mutation paths (`count_recent_writes`, `commit_artifacts`, `retire_artifact`, `restore_artifact`, `purge_scopes`) or online read paths (`recall`, `memory_search`, `memory_read_evidence`) aborts/rolls back and propagates without bypassing rate limits, reporting false success, or returning unauthenticated/unsanitized text.
- **Controlled Degradation:** When external `EmbeddingClient` is unavailable, times out, or returns invalid/mismatched vectors, reads fall back to lexical plus raw-source retrieval and writes commit with `embedding=None` preserving lexical recall; when a custom `TokenCounter.count` raises or violates contract, execution falls back to the built-in CJK estimator.

### 8. Observability Red Lines and Protocol Telemetry Inputs

- **Text Privacy Red Line:** Traces, token ledgers, and security audit logs must **never persist raw chat text, user `query`, `title`, `summary`, `detail`, or `RecallPayload.context`**.
- **Cost Metering and Telemetry Inputs:** Every engine-initiated LLM or embedding call must be metered, preferring provider `TokenUsage` and falling back to `TokenCounter`. This proposal exposes `RecallPayload.trace_id`, `SearchResponse` fields `total_candidates`, `capped_hits`, and `latencies_ms`, `SearchHit.score_breakdown`, and provider `model_id` / `usage`.

## Drawbacks

- **Multi-hop history traversal:** Flat immutable artifacts with chained superseding avoid two-table revision complexity, at the cost of following `superseded_by` hops to inspect deep edit histories; IM fact chains are typically only a few hops.
- **Stricter group write and mutation gates:** Forbidding `member` and `:user:` `constraint` writes and restricting shared-group `member` mutations to sole-authored `fact` items means informal conventions remain `episodic` facts until confirmed by a group admin.
- **Narrow race window without cross-turn `purge_epoch`:** Omitting `purge_epoch` from all APIs and host turn state substantially simplifies contracts and host plugins; source-backed writes remain protected by the single-writer queue and `source_id` existence checks, leaving only a negligible window for sourceless active tool writes interleaved with a rare physical purge.
- **Dual storage footprint:** Retaining immutable `SourceEvent` alongside derived `Artifact` increases disk usage, mitigated by `prune_unreferenced_sources`.

## Rationale and Alternatives

- **Prompt-only privacy isolation—rejected:** Studies such as ConfAIde and PrivacyLens show prompts cannot stop cross-context leakage; isolation must be enforced in `ScopePolicy` and storage queries.
- **Two-tier `Artifact` / `ArtifactRevision` model—rejected:** Flat immutable nodes with single-transaction chained superseding are cleaner across bitemporal updates, cross-tier corrections, and N→1 merges.
- **Synthetic companion sources and in-transaction quota eviction—deferred/rejected:** Writing synthetic non-chat rows into raw source storage complicates indexing and constraints; embedding sole-author quota eviction inside `commit_artifacts` adds disproportionate transaction complexity when pre-write rate limiting and `max_per_sender` suffice for this RFC.
- **Sourceless parent derivation and persistent retry/cursor queues—deferred:** Offline consolidation is out of scope for this RFC, and single-node extractors can use in-memory bounded retry; both can be added via forward schema migrations once validated by ablation.

## Prior Art

- **Unified Memory Taxonomy (Forms–Functions–Dynamics):** [Memory in the Age of AI Agents (arXiv:2512.13564)](https://arxiv.org/abs/2512.13564)
- **Agent Context Privacy Leakage:** [ConfAIde (arXiv:2310.17884)](https://arxiv.org/abs/2310.17884), [PrivacyLens (arXiv:2409.00138)](https://arxiv.org/abs/2409.00138)
- **Memory Poisoning and Origin Laundering:** [MINJA (arXiv:2503.03704)](https://arxiv.org/abs/2503.03704), [MemoryGraft (arXiv:2512.16962)](https://arxiv.org/abs/2512.16962), [AgentPoison (arXiv:2407.12784)](https://arxiv.org/abs/2407.12784)
- **Bitemporal Memory Modeling:** [Zep / Graphiti (arXiv:2501.13956)](https://arxiv.org/abs/2501.13956)
- **Knowledge Updates, Abstention, and Decay:** [LongMemEval (arXiv:2410.10813)](https://arxiv.org/abs/2410.10813), [MemoryBank (arXiv:2305.10250)](https://arxiv.org/abs/2305.10250)
- **Cognitive Constraints and Behavioral Consistency:** [LoCoMo-Plus (arXiv:2602.10715)](https://arxiv.org/abs/2602.10715)
- **Memory Tax and Raw-Source Fallback:** [Memory Tax (arXiv:2610.34073)](https://arxiv.org/abs/2610.34073), [arXiv:2610.29823](https://arxiv.org/abs/2610.29823)
- **Source / Artifact / Lineage Governance Reference:** [OceanBase PowerContext](https://github.com/oceanbase/powercontext)

## Unresolved Questions

- **Anti-flooding and decay calibration:** Rate-limit windows and counts, per-turn tool caps, initial `strength`, `strength_delta`, `max_strength`, decay parameters, and `max_per_sender` will be empirically calibrated in offline evaluation.
- **Abstention threshold calibration:** Score thresholds triggering `abstained == True` will be calibrated on offline benchmark datasets.

## Future Possibilities

- Pluggable `GraphStore`, `ExternalKnowledgeSource`, and source-reanchored offline consolidation after apples-to-apples A/B ablation.
- Additional `ScopePolicy[Ctx]` implementations for non-IM multi-agent workflows without modifying storage or retrieval layers.
