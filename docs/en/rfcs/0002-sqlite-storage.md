English · [中文](../../zh/rfcs/0002-sqlite-storage.md)

# RFC 0002: SQLite Storage and Hybrid Search

- **Proposal Name**: `sqlite_storage`
- **Start Date**: `2027-01-01`
- **Status**: `Accepted`
- **RFC PR**: *(link to PR once opened)*
- **Tracking Issue**: *(optional)*

## Summary

This RFC defines the complete engineering contract for **LociMem**'s default embedded single-file SQLite storage and retrieval backend, covering the cross-language SQLite Schema ABI, the `aiosqlite` async single-writer queue and short-lived read-snapshot concurrency model, transactional atomic boundaries and deterministic error mapping for all 12 methods of the unified `MemoryStore`, zero-dictionary deterministic CJK + ASCII FTS5 indexing, literal byte-prefix range queries for `ScopeFilter`, the four-stage `SearchIndex.search` hybrid retrieval pipeline, and the internal replacement boundary for optional `sqlite-vec` acceleration — establishing persistence and retrieval invariants with zero chat-host coupling, zero external services, and zero default native C extensions.

## Motivation

Persisting a multi-tenant, four-quadrant long-term memory engine into an embedded single-file SQLite database exposes five recurring failure modes:

1. **Cross-language Schema ABI drift:** Mixing language-specific serialization (such as `pickle`), lexicographical SQL ordering on text enums that inverts authority ranks (such as `'system' < 'untrusted'`), variable-width ISO timestamp strings, or version-dependent tokenizer extensions prevents Rust, Go, or TypeScript runtimes from safely reading and writing the same database file.
2. **Async single-file write deadlocks and hot-path stalls:** Under `aiosqlite` default implicit transactions, concurrent `BEGIN DEFERRED` reads upgrading to writes fail immediately with `SQLITE_BUSY` while bypassing `busy_timeout`; long read transactions or vector dot products on the main async event loop block WAL checkpoints and stall online latency.
3. **Store/index desynchronization and extra cache-state drift:** Maintaining `MemoryStore` and `SearchIndex` separately, or layering a second mutable application-level vector cache outside SQLite MVCC, causes invisible writes or resurrection of physically purged memories.
4. **`LIKE` wildcard leaks and full-tenant scans:** Matching `ScopeFilter.scope_prefixes` with unescaped `LIKE` introduces `%`/`_` wildcard leaks, while naive `OR` predicates cause SQLite to fall back to full-tenant index scans whose latency grows with unrelated groups.
5. **Heavy CJK segmentation dependencies and query syntax failures:** Third-party CJK segmentation dictionaries or native C extensions break zero-dependency single-file deployment and cross-language reproducibility, while unescaped user punctuation or FTS5 reserved keywords (`AND`, `OR`, `NOT`, `NEAR`) trigger query syntax errors.

This RFC establishes these invariants at the schema ABI, transactional concurrency, and hybrid retrieval layers before any SQLite storage implementation code is written.

## Guide-level Explanation

### Core Concepts and Operation

- **Cross-Language SQLite Storage ABI and Explicit Migrations:** The single-file database uses exclusively SQLite `STRICT` standard column types, lowercase UUIDv7 primary keys, integer `trust_tier` ranks (`0..3`), signed 64-bit integer microsecond timestamps (`*_us`), strict UTF-8 JSON, and little-endian L2-normalized `float32` BLOBs. Startup verifies SQLite version and FTS5, checks a contiguous `schema_migrations` prefix against `PRAGMA user_version` inside one transaction, and applies forward-only migrations, failing closed on newer versions, gaps, or tampered checksums.
- **Single-Writer Queue and Short-Lived Read Snapshots:** All writes serialize through an in-process async single-writer queue on one dedicated writer connection (`isolation_level=None`) with explicit `BEGIN IMMEDIATE`; reads borrow from a separate read-only pool (`PRAGMA query_only = ON`) with explicit `BEGIN DEFERRED` short snapshots and close the read transaction before offloading `numpy` computation.
- **Unified Transactional Facet with Zero Application-Level Vector Cache:** One `SQLiteMemoryStore` in `src/locimem/storage/` implements both `MemoryStore` and `SearchIndex` with immediate same-transaction visibility; relying on SQLite Page Cache and WAL snapshots without an external mutable vector cache prevents cross-process purge resurrection by construction, with zero IM semantics, host objects, LLM callbacks, or wall-clock reads on data/retrieval paths.
- **Zero-Dictionary Deterministic CJK + ASCII FTS5:** Application-level unigram/bigram pre-tokenization over fixed Unicode ranges paired with FTS5 `tokenize = 'ascii'` requires zero external dictionaries or native C extensions and produces identical tokens across languages and SQLite versions.

### Storage Table Responsibilities

| Table / Virtual Table | Primary Key | Responsibility and Isolation Boundary |
| :--- | :--- | :--- |
| `schema_migrations` | `version` (`INTEGER`) | Bootstrapped forward-only SQL migration ledger and SHA-256 checksums synced with `PRAGMA user_version` |
| `sources` | `source_id` (UUIDv7) | Immutable raw chat input events with four-state `processed_state` |
| `artifacts` | `artifact_id` (UUIDv7) | Flat immutable derived memories with three content layers (`title`, `summary`, `detail_json`), bitemporal timestamps, lifecycle status, and strength |
| `artifact_lineage` | `lineage_id` (internal UUIDv7) | Evidence and attribution provenance inheriting `(tenant_id, scope_id)` with separate sourced/sourceless uniqueness |
| `artifact_embeddings` | `artifact_id` (UUIDv7) | Sole cross-language vector ABI source of truth storing fingerprint, dimension, and little-endian L2-normalized `float32` BLOB |
| `sources_fts` / `sources_fts_map` | FTS5 internal rowid / `source_id` | Whitelisted raw-source pre-tokenized inverted index and internal O(log N) deletion map |
| `artifacts_fts` / `artifacts_fts_map` | FTS5 internal rowid / `artifact_id` | Artifact `title`/`summary` pre-tokenized inverted index and internal O(log N) deletion map |

## Reference-level Explanation

### 1. Cross-Language SQLite Schema ABI

#### Physical Types, Value Encoding, and Zero-Host Boundary Invariants

Storage and retrieval layers **must never** parse or hard-code `dm:`, `group:`, or `persona:` string rules and never accept chat-host objects or LLM callbacks. All 12 `MemoryStore` methods and `SearchIndex.search` **never** read the system wall clock, including `datetime.now`, `time.time`, `CURRENT_TIMESTAMP`, and `unixepoch('now')`; every temporal boundary arrives explicitly via `now`, `created_at`, `valid_from`, `accessed_at`, `since`, or `older_than`. The **sole exception** is operational DDL migration audit metadata `schema_migrations.applied_at_us`, which records current UTC time at startup migration apply and never participates in domain logic, queries, or replay. Persisted value types are strictly bounded as follows:

| Logical Concept | SQLite Physical Type | Cross-Language Encoding and Invariants |
| :--- | :--- | :--- |
| Persistent entity primary keys (`source_id`, `artifact_id`, `lineage_id`) | `TEXT` | RFC 9562 lowercase hyphenated 36-byte UTF-8 UUIDv7; SQLite `rowid` must never appear in public models, APIs, logs, or business foreign keys |
| Trust tier (`trust_tier`, `sender_trust_tier`, `origin_trust_tier`) | `INTEGER` | Integer rank: `0=untrusted`, `1=member`, `2=scope_admin`, `3=system`; SQL `<`/`>` comparisons operate exclusively on this integer rank and never on text enums |
| Timezone-aware UTC timestamps (`*_us`) | `INTEGER` | Signed 64-bit integer microseconds (`int64`) relative to Unix epoch `1970-01-01T00:00:00Z`, valid closed range `[-62135596800000000, 253402300799999999]`, spanning `0001-01-01T00:00:00.000000Z` through `9999-12-31T23:59:59.999999Z`, supporting exact SQL instant comparison, sorting, and delta subtraction |
| Structured JSON containers (`metadata_json`, `detail_json`) | `TEXT` | RFC 8259 strict UTF-8 JSON object text; forbids `NaN`, `Infinity`, lone UTF-16 surrogates, `pickle`, and language-bound serialization |
| Embedding vectors (`vector_blob`) | `BLOB` | Contiguous little-endian IEEE-754 `float32` bytes satisfying `LENGTH(vector_blob) = vector_dim * 4`, `vector_dim >= 1`, finite components, and `float64`-accumulated L2 norm `|norm - 1.0| <= 1e-3` |
| String ordering and UTF-8 byte caps | `TEXT` (`BINARY`) | Default `BINARY` collation, i.e., case-sensitive raw UTF-8 byte order; all `CHECK` byte caps use SQLite 3.37+-portable `LENGTH(CAST(col AS BLOB))` with caps per [RFC 0001](0001-core-model.md) Section 1 and DDL below |

**Exact integer UTC microsecond conversion:** Floating-point `int(dt.timestamp() * 1_000_000)` is forbidden: IEEE-754 `float64` has only 53 bits of significand and loses 1 µs precision for distant years. Encoding and decoding must use pure integer arithmetic: `delta = dt_utc - 1970-01-01T00:00:00Z`, `ts_us = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds`, and inversely `dt_utc = 1970-01-01T00:00:00Z + timedelta(microseconds=ts_us)`.

#### Minimum SQLite Version and PRAGMA Baseline

- **Minimum SQLite version:** `>= 3.37.0` compiled with `ENABLE_FTS5` to support `STRICT` tables, expression unique indexes, partial indexes, row-value comparisons, UPSERT, and built-in FTS5; initialization explicitly checks version and FTS5 availability and raises `StorageError(retryable=False)` if unmet.
- **Per-connection initialization baseline:** Every writer and reader connection **must** apply these settings immediately upon opening; the writer connection additionally runs `PRAGMA optimize` once on graceful close to maintain planner statistics:

| PRAGMA / Driver Option | Writer Connection | Reader Connection | Contract Purpose |
| :--- | :--- | :--- | :--- |
| `isolation_level` | `None` | `None` | Disables driver implicit transactions so storage explicitly controls `BEGIN IMMEDIATE`, `BEGIN DEFERRED`, `COMMIT`, and `ROLLBACK` |
| `PRAGMA journal_mode` | `WAL` | *(inherits DB)* | Enables concurrent snapshot reads alongside the single writer |
| `PRAGMA foreign_keys` | `ON` | `ON` | Per-connection SQLite toggle enforcing all composite foreign keys |
| `PRAGMA busy_timeout` | `5000` (configurable `>= 1`) | `5000` (configurable `>= 1`) | Bounded millisecond wait for transient cross-process or checkpoint locks, effective with `BEGIN IMMEDIATE` |
| `PRAGMA synchronous` | `NORMAL` (optional `FULL`) | *(inherits)* | Standard WAL durability mode avoiding per-commit extra fsync |
| `PRAGMA temp_store` | `MEMORY` | `MEMORY` | Keeps temporary sorts and intermediate sets in memory |
| `PRAGMA cache_size` | `-16000` (~16 MiB) | `-16000` | Caps SQLite page cache memory footprint |
| `PRAGMA wal_autocheckpoint` | `1000` | *(inherits)* | Triggers passive checkpoints (~4 MiB) so WAL files stay bounded |
| `PRAGMA trusted_schema` | `OFF` | `OFF` | Security hardening against untrusted schema views or triggers |
| `PRAGMA recursive_triggers` | `OFF` | `OFF` | Core schema defines zero triggers for deterministic execution |
| `PRAGMA query_only` | `OFF` | `ON` | Kernel-level read-only enforcement on reader connections |

#### Complete SQLite Schema ABI DDL

All regular tables except FTS5 virtual tables specify `STRICT`. SQLite `STRICT` silently performs lossless scalar coercions (such as `123 → '123'` and `'456' → 456`) and rejects only lossy or incompatible types, so strict typing remains jointly enforced by application boundary models.

All foreign keys uniformly specify **`ON DELETE NO ACTION`**, forbidding `ON DELETE CASCADE` and `ON DELETE SET NULL`. `ON DELETE NO ACTION` is chosen over `ON DELETE RESTRICT` because SQLite evaluates `RESTRICT` row by row during a `DELETE`, causing batch deletion of self-referencing `artifacts.superseded_by` chains to fail depending on B-tree scan order; `ON DELETE NO ACTION` never cascades and never nulls references, validating at statement end instead so deleting a complete purge boundary succeeds in one statement while any partial deletion leaving dangling references immediately raises `SQLITE_CONSTRAINT_FOREIGNKEY`.

**Bootstrap table DDL (created at startup outside the `version = 1` migration body):**

```sql
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY
        CHECK (version >= 1),
    name TEXT NOT NULL
        CHECK (LENGTH(CAST(name AS BLOB)) BETWEEN 1 AND 128),
    checksum TEXT NOT NULL
        CHECK (LENGTH(CAST(checksum AS BLOB)) = 64),
    applied_at_us INTEGER NOT NULL
        CHECK (applied_at_us BETWEEN -62135596800000000 AND 253402300799999999)
) STRICT;
```

**Initial migration DDL (`version = 1`, `name = 'initial_schema'`):**

```sql
CREATE TABLE sources (
    source_id TEXT PRIMARY KEY
        CHECK (LENGTH(CAST(source_id AS BLOB)) = 36),
    tenant_id TEXT NOT NULL
        CHECK (LENGTH(CAST(tenant_id AS BLOB)) BETWEEN 1 AND 64),
    scope_id TEXT NOT NULL
        CHECK (LENGTH(CAST(scope_id AS BLOB)) BETWEEN 1 AND 512),
    sender_id TEXT NOT NULL
        CHECK (LENGTH(CAST(sender_id AS BLOB)) BETWEEN 1 AND 128),
    sender_name_snapshot TEXT NULL,
    sender_trust_tier INTEGER NOT NULL
        CHECK (sender_trust_tier IN (0, 1, 2)),
    role TEXT NOT NULL
        CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL
        CHECK (LENGTH(CAST(content AS BLOB)) BETWEEN 1 AND 16384),
    metadata_json TEXT NOT NULL
        CHECK (LENGTH(CAST(metadata_json AS BLOB)) >= 2),
    processed_state TEXT NOT NULL
        CHECK (processed_state IN ('pending', 'processed', 'skipped', 'failed')),
    created_at_us INTEGER NOT NULL
        CHECK (created_at_us BETWEEN -62135596800000000 AND 253402300799999999),
    UNIQUE (tenant_id, source_id),
    UNIQUE (tenant_id, scope_id, source_id),
    CHECK (
        NOT (
            (role = 'assistant' OR sender_trust_tier = 0)
            AND processed_state != 'skipped'
        )
    )
) STRICT;

CREATE TABLE artifacts (
    artifact_id TEXT PRIMARY KEY
        CHECK (LENGTH(CAST(artifact_id AS BLOB)) = 36),
    tenant_id TEXT NOT NULL
        CHECK (LENGTH(CAST(tenant_id AS BLOB)) BETWEEN 1 AND 64),
    scope_id TEXT NOT NULL
        CHECK (LENGTH(CAST(scope_id AS BLOB)) BETWEEN 1 AND 512),
    family TEXT NOT NULL
        CHECK (
            LENGTH(CAST(family AS BLOB)) BETWEEN 1 AND 64
            AND family NOT IN ('source', 'all')
        ),
    kind TEXT NOT NULL
        CHECK (kind IN ('fact', 'constraint')),
    title TEXT NOT NULL
        CHECK (LENGTH(CAST(title AS BLOB)) BETWEEN 1 AND 256),
    summary TEXT NOT NULL
        CHECK (LENGTH(CAST(summary AS BLOB)) BETWEEN 1 AND 4096),
    detail_json TEXT NOT NULL
        CHECK (LENGTH(CAST(detail_json AS BLOB)) >= 2),
    valid_from_us INTEGER NOT NULL
        CHECK (valid_from_us BETWEEN -62135596800000000 AND 253402300799999999),
    superseded_by TEXT NULL
        CHECK (
            superseded_by IS NULL
            OR LENGTH(CAST(superseded_by AS BLOB)) = 36
        ),
    confidence REAL NOT NULL
        CHECK (confidence >= 0.0 AND confidence <= 1.0),
    strength REAL NOT NULL
        CHECK (strength > 0.0 AND strength < 9e999),
    last_accessed_at_us INTEGER NULL
        CHECK (
            last_accessed_at_us IS NULL
            OR last_accessed_at_us BETWEEN -62135596800000000 AND 253402300799999999
        ),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'retired')),
    decay_policy TEXT NOT NULL
        CHECK (decay_policy IN ('none', 'episodic')),
    trust_tier INTEGER NOT NULL
        CHECK (trust_tier IN (1, 2, 3)),
    created_at_us INTEGER NOT NULL
        CHECK (created_at_us BETWEEN -62135596800000000 AND 253402300799999999),
    UNIQUE (tenant_id, scope_id, artifact_id),
    FOREIGN KEY (tenant_id, scope_id, superseded_by)
        REFERENCES artifacts (tenant_id, scope_id, artifact_id)
        ON DELETE NO ACTION,
    CHECK (NOT (status = 'retired' AND superseded_by IS NOT NULL)),
    CHECK (
        superseded_by IS NULL
        OR superseded_by != artifact_id
    )
) STRICT;

CREATE TABLE artifact_lineage (
    lineage_id TEXT PRIMARY KEY
        CHECK (LENGTH(CAST(lineage_id AS BLOB)) = 36),
    tenant_id TEXT NOT NULL
        CHECK (LENGTH(CAST(tenant_id AS BLOB)) BETWEEN 1 AND 64),
    scope_id TEXT NOT NULL
        CHECK (LENGTH(CAST(scope_id AS BLOB)) BETWEEN 1 AND 512),
    artifact_id TEXT NOT NULL
        CHECK (LENGTH(CAST(artifact_id AS BLOB)) = 36),
    source_id TEXT NULL
        CHECK (source_id IS NULL OR LENGTH(CAST(source_id AS BLOB)) = 36),
    origin_sender_id TEXT NOT NULL
        CHECK (LENGTH(CAST(origin_sender_id AS BLOB)) BETWEEN 1 AND 128),
    origin_trust_tier INTEGER NOT NULL
        CHECK (origin_trust_tier IN (1, 2, 3)),
    FOREIGN KEY (tenant_id, scope_id, artifact_id)
        REFERENCES artifacts (tenant_id, scope_id, artifact_id)
        ON DELETE NO ACTION,
    FOREIGN KEY (tenant_id, source_id)
        REFERENCES sources (tenant_id, source_id)
        ON DELETE NO ACTION
) STRICT;

CREATE UNIQUE INDEX uq_artifact_lineage_source
    ON artifact_lineage (artifact_id, source_id)
    WHERE source_id IS NOT NULL;

CREATE UNIQUE INDEX uq_artifact_lineage_sourceless
    ON artifact_lineage (artifact_id, origin_sender_id)
    WHERE source_id IS NULL;

CREATE TABLE artifact_embeddings (
    artifact_id TEXT PRIMARY KEY
        CHECK (LENGTH(CAST(artifact_id AS BLOB)) = 36),
    tenant_id TEXT NOT NULL
        CHECK (LENGTH(CAST(tenant_id AS BLOB)) BETWEEN 1 AND 64),
    scope_id TEXT NOT NULL
        CHECK (LENGTH(CAST(scope_id AS BLOB)) BETWEEN 1 AND 512),
    embedding_fingerprint TEXT NOT NULL
        CHECK (LENGTH(CAST(embedding_fingerprint AS BLOB)) BETWEEN 1 AND 256),
    vector_dim INTEGER NOT NULL
        CHECK (vector_dim >= 1),
    vector_blob BLOB NOT NULL
        CHECK (LENGTH(vector_blob) = vector_dim * 4),
    created_at_us INTEGER NOT NULL
        CHECK (created_at_us BETWEEN -62135596800000000 AND 253402300799999999),
    FOREIGN KEY (tenant_id, scope_id, artifact_id)
        REFERENCES artifacts (tenant_id, scope_id, artifact_id)
        ON DELETE NO ACTION
) STRICT;

CREATE VIRTUAL TABLE sources_fts USING fts5(
    source_id UNINDEXED,
    tenant_id UNINDEXED,
    scope_id UNINDEXED,
    content_tokens,
    tokenize = 'ascii'
);

CREATE TABLE sources_fts_map (
    source_id TEXT PRIMARY KEY
        CHECK (LENGTH(CAST(source_id AS BLOB)) = 36),
    tenant_id TEXT NOT NULL
        CHECK (LENGTH(CAST(tenant_id AS BLOB)) BETWEEN 1 AND 64),
    scope_id TEXT NOT NULL
        CHECK (LENGTH(CAST(scope_id AS BLOB)) BETWEEN 1 AND 512),
    fts_rowid INTEGER NOT NULL,
    FOREIGN KEY (tenant_id, scope_id, source_id)
        REFERENCES sources (tenant_id, scope_id, source_id)
        ON DELETE NO ACTION
) STRICT;

CREATE VIRTUAL TABLE artifacts_fts USING fts5(
    artifact_id UNINDEXED,
    tenant_id UNINDEXED,
    scope_id UNINDEXED,
    title_tokens,
    summary_tokens,
    tokenize = 'ascii'
);

CREATE TABLE artifacts_fts_map (
    artifact_id TEXT PRIMARY KEY
        CHECK (LENGTH(CAST(artifact_id AS BLOB)) = 36),
    tenant_id TEXT NOT NULL
        CHECK (LENGTH(CAST(tenant_id AS BLOB)) BETWEEN 1 AND 64),
    scope_id TEXT NOT NULL
        CHECK (LENGTH(CAST(scope_id AS BLOB)) BETWEEN 1 AND 512),
    fts_rowid INTEGER NOT NULL,
    FOREIGN KEY (tenant_id, scope_id, artifact_id)
        REFERENCES artifacts (tenant_id, scope_id, artifact_id)
        ON DELETE NO ACTION
) STRICT;

CREATE INDEX idx_sources_pending_queue
    ON sources (tenant_id, created_at_us, source_id, scope_id)
    WHERE processed_state = 'pending'
      AND role = 'user'
      AND sender_trust_tier > 0;

CREATE INDEX idx_artifacts_active_scope
    ON artifacts (tenant_id, scope_id, family)
    WHERE status = 'active' AND superseded_by IS NULL;

CREATE INDEX idx_artifacts_superseded_by
    ON artifacts (tenant_id, scope_id, superseded_by)
    WHERE superseded_by IS NOT NULL;

CREATE INDEX idx_artifact_lineage_artifact
    ON artifact_lineage (tenant_id, artifact_id, scope_id, origin_sender_id);

CREATE INDEX idx_artifact_lineage_sender
    ON artifact_lineage (tenant_id, origin_sender_id, scope_id, artifact_id);

CREATE INDEX idx_artifact_lineage_tenant_source
    ON artifact_lineage (tenant_id, source_id, scope_id)
    WHERE source_id IS NOT NULL;

CREATE INDEX idx_artifact_embeddings_fp_dim
    ON artifact_embeddings (tenant_id, embedding_fingerprint, vector_dim);
```

- **Composite foreign keys, split partial unique indexes, and lean hot-path index design:**
  - SQLite composite foreign keys follow `MATCH SIMPLE`: when `source_id IS NULL`, `(tenant_id, source_id)` is satisfied automatically; when `source_id IS NOT NULL`, SQLite enforces same-`tenant_id` source existence. Likewise, `superseded_by` enforces same-`(tenant_id, scope_id)` target existence, backed by partial index `idx_artifacts_superseded_by` to prevent O(N²) FK verification during bulk `artifacts` deletes.
  - `uq_artifact_lineage_source` and `uq_artifact_lineage_sourceless` enforce distinct non-null `source_id` values and distinct sourceless `origin_sender_id` values within each `artifact_id`.
  - Secondary indexes are limited strictly to hot paths and FK checks, guaranteeing stable index hits with zero `ANALYZE` and zero `INDEXED BY` while cutting write amplification:
    - `sources` indexes only the tiny active queue via `idx_sources_pending_queue`, while terminal pruning reuses `UNIQUE (tenant_id, scope_id, source_id)`.
    - `artifacts` narrows `idx_artifacts_active_scope` to `(tenant_id, scope_id, family)` with no overlapping full-table index.
    - `artifact_lineage` orders `(tenant_id, artifact_id, scope_id, origin_sender_id)` for `search` batch hydration, sort-free `get_artifact`, and FK checks, and `(tenant_id, origin_sender_id, scope_id, artifact_id)` for exact and prefix `count_recent_writes`.
    - `artifact_embeddings` reuses `PRIMARY KEY (artifact_id)` for vector retrieval and purges.
  - `idx_artifact_embeddings_fp_dim` explicitly leads with `tenant_id`, isolating embedding fingerprint/dimension namespaces across tenants and preventing full-table vector BLOB scans on new fingerprints or new tenants.
  - `sources_fts_map.fts_rowid` and `artifacts_fts_map.fts_rowid` serve solely as internal FTS5 deletion handles and are never exposed externally; they are monotonically assigned by FTS5 `lastrowid` and remain stable across `VACUUM` because FTS5 `*_content` shadow tables use explicit `INTEGER PRIMARY KEY`. `purge_scopes` joins parent `UNIQUE (tenant_id, scope_id, ...)` indexes against child PKs, eliminating dedicated `*_scope` map indexes.
- **Physical foreign-key deletion order (child before parent):** Every physical deletion must execute in strict topological order `artifacts_fts → artifacts_fts_map → sources_fts → sources_fts_map → artifact_embeddings → artifact_lineage → artifacts → sources` to guarantee zero foreign-key conflicts.

#### Explicit Schema Migration Strategy

- **Forward-only numbered SQL migrations and cross-language checksum specification:** The initial migration is `version = 1`; each schema evolution is an immutable numbered script `(version, name, sql)` without SQLAlchemy or ORM reflection layers. `checksum` is strictly defined as the 64-character lowercase SHA-256 hex digest of the UTF-8 bytes of `sql` after normalizing all `\r\n` and `\r` line endings to `\n` and trimming leading/trailing whitespace, ensuring cross-language runtimes share identical immutable migration SQL text without platform line-ending drift.
- **Atomic startup upgrade and Fail-Closed guard:** The writer acquires the single-writer lock, starts `BEGIN IMMEDIATE`, creates the bootstrap `schema_migrations` table, and reads all rows ordered by `version ASC` alongside `PRAGMA user_version` (letting `n` be the applied count):
  - Verifies applied versions form an exact contiguous prefix `1..n`, `n == PRAGMA user_version <= max_code_version`, and every `(version, name, checksum)` matches the embedded migration list; any mismatch executes `ROLLBACK` and raises `StorageError(retryable=False)`.
  - Otherwise applies pending migrations `n + 1..max_version` sequentially, records each in `schema_migrations`, updates `PRAGMA user_version = <version>`, and executes `COMMIT`.

### 2. `aiosqlite` Concurrency Model and Transactional Contracts for Unified `MemoryStore`

#### Connection Topology, Transaction Boundaries, and Cancellation Pass-Through

- **Async single-writer queue and explicit `BEGIN IMMEDIATE`:** All 8 mutating methods serialize through one in-process `asyncio.Lock` single-writer queue onto one dedicated writer connection, executing explicit `BEGIN IMMEDIATE` → SQL validation and mutation → `COMMIT`, or `ROLLBACK` on error. `BEGIN IMMEDIATE` acquires the `RESERVED` lock up front, avoiding read-to-write upgrade deadlocks that bypass `busy_timeout`; committed changes are immediately visible to subsequent `SearchIndex.search` calls.
- **Read-only connection pool and short-lived snapshots:** All 4 read-only methods and `SearchIndex.search` borrow a connection from a bounded read-only pool, open explicit `BEGIN DEFERRED`, complete all snapshot queries, and **immediately close the read transaction** before returning the connection. `SearchIndex.search` ends its SQLite read transaction before offloading `numpy` computation via `asyncio.to_thread`, neither stalling WAL checkpoints nor blocking the main event loop.
- **Task cancellation pass-through (`asyncio.CancelledError`):** Error normalization catches only `Exception`, never `BaseException`. If a coroutine is cancelled inside an uncommitted transaction, cleanup wraps a minimal `ROLLBACK` in `asyncio.shield`; if a secondary cancellation interrupts cleanup before `ROLLBACK` is confirmed complete, the tainted connection must be closed and discarded for on-demand recreation (never returned to the pool or reused dirty); locks must be released, and **`asyncio.CancelledError` must be unconditionally re-raised untouched** — never wrapped as `StorageError` or used to transition sources to `failed`.

#### `MemoryStore` Transactional Contracts

| Method | Transaction Mode | SQL Validation Order and Atomic Boundary |
| :--- | :--- | :--- |
| `append_source` | Write `BEGIN IMMEDIATE` | Validates and forces non-whitelisted rows to `processed_state = 'skipped'`, executes `INSERT INTO sources`, and pre-tokenizes whitelisted rows into `sources_fts` + `sources_fts_map` |
| `get_artifact` | Read `BEGIN DEFERRED` | Queries `artifacts` and `artifact_lineage` in one snapshot, returning `COLLATE BINARY ASC` deduplicated `origin_sender_ids`, or `None` if absent or unauthorized |
| `count_recent_writes` | Read `BEGIN DEFERRED` | Joins `artifact_lineage` (`idx_artifact_lineage_sender`) and `artifacts` matching `scope_filter`, `a.created_at_us >= since_us`, `l.origin_sender_id = ?`, and optional `a.trust_tier = ?` for `COUNT(DISTINCT a.artifact_id)`, ignoring `status` and `superseded_by` |
| `commit_artifacts` | Write `BEGIN IMMEDIATE` | Validates boundary model pre-transaction, then executes the SQLite atomic sequence below |
| `get_evidence` | Read `BEGIN DEFERRED` | Returns `None` on malformed `ref`; `FAMILY/ID` queries `artifacts`, `artifact_lineage`, and whitelisted `sources` under the same `scope_filter` ordered by `(created_at_us ASC, source_id BINARY ASC)`; `source/{id}` returns only whitelisted `sources` under `scope_filter` |
| `record_explicit_access` | Write `BEGIN IMMEDIATE` | Single conditional update on active non-superseded row: `last_accessed_at_us = MAX(COALESCE(last_accessed_at_us, :accessed_at_us), :accessed_at_us)`, incrementing `strength` capped at `max_strength`, with 0 matched rows as a safe no-op |
| `retire_artifact` | Write `BEGIN IMMEDIATE` | Checks existence (`NotFoundError`) and active non-superseded state (`ConflictError`), sets `status = 'retired'`, and preserves `superseded_by`, lineage, embeddings, and `artifacts_fts` |
| `list_pending_sources` | Read `BEGIN DEFERRED` | Scans `idx_sources_pending_queue` for whitelisted `pending` rows (optionally scoped by `scope_id = ?`) ordered by `(created_at_us ASC, source_id COLLATE BINARY ASC)` up to `limit` |
| `update_source_state` | Write `BEGIN IMMEDIATE` | Safe no-op if absent; forbids moving `assistant`/`untrusted` off `skipped` (`ValidationError`); updates `processed_state` |
| `restore_artifact` | Write `BEGIN IMMEDIATE` | Checks existence (`NotFoundError`) and `status = 'retired' AND superseded_by IS NULL` (`ConflictError`), sets `status = 'active'` |
| `prune_unreferenced_sources` | Write `BEGIN IMMEDIATE` | Uses `UNIQUE (tenant_id, scope_id, source_id)` and tenant-wide `idx_artifact_lineage_tenant_source` `NOT EXISTS` to select expired terminal unreferenced sources, deleting `sources_fts`, `sources_fts_map`, and `sources` in chunks or via an in-transaction `TEMP TABLE` |
| `purge_scopes` | Write `BEGIN IMMEDIATE` | (1) **Incomplete guard:** raises `ValidationError` and rolls back if any `artifact_lineage` outside `scope_filter` references `sources` inside it; (2) executes the 8-step child-before-parent hard delete from Section 1 and returns total deleted `artifacts + sources` |

**SQLite single-transaction sequence for `commit_artifacts(request)`:** Domain rules follow [RFC 0001](0001-core-model.md) Sections 2 & 5, executing strictly in three steps inside the transaction.

1. **Lineage and `supersedes` pre-checks:** Verify every non-null `source_id` exists, matches `source.scope_id == item.source_scope_id`, satisfies the whitelist and exact `origin_*` attribution, and upholds zero-exception anti-laundering, raising `ValidationError` on failure; verify every `supersedes` target pre-existed this batch: `NotFoundError` if absent, `ValidationError` on family/time mismatch, and `ConflictError` if inactive or superseded.
2. **Insert new artifacts before linking self-referencing edges:** First `INSERT INTO artifacts` for all new rows to satisfy the self-referencing FK, then atomically `UPDATE artifacts SET superseded_by = :new_id WHERE ... AND status = 'active' AND superseded_by IS NULL` asserting `rowcount == 1`; old `artifacts_fts` rows remain intact.
3. **Write lineages, tenant-isolated embeddings, FTS5, and `mark_sources_processed`:** Insert `artifact_lineage` with generated `lineage_id`; check same-`request.tenant_id`, same-`embedding_fingerprint` `vector_dim` via `idx_artifact_embeddings_fp_dim`, raising `ValidationError` on mismatch, before inserting `artifact_embeddings`; pre-tokenize into `artifacts_fts` + `artifacts_fts_map`; verify and mark `mark_sources_processed` whitelisted sources as `processed`, then `COMMIT`.

#### Deterministic Mapping from SQLite Driver Errors to Domain Exceptions

Raw `sqlite3.Error` / `aiosqlite.Error` exceptions must never cross protocol boundaries and map deterministically by **numeric `sqlite_errorcode`** and statement context. Exact extended codes match first, followed by primary code `code & 0xFF`; never rely on `sqlite_errorname` strings, as Python runtimes return `'unknown'` for `SQLITE_CONSTRAINT_DATATYPE = 3091`:

| Underlying Exception / SQLite Error Code | Target Domain Exception | Caller Semantics |
| :--- | :--- | :--- |
| `asyncio.CancelledError` | **Pass through untouched** | Re-raise directly after rollback cleanup; never wrap |
| Boundary/domain pre-check failure, `SQLITE_CONSTRAINT_CHECK`, `SQLITE_CONSTRAINT_NOTNULL`, `SQLITE_CONSTRAINT_DATATYPE` (`3091`), `SQLITE_CONSTRAINT_FOREIGNKEY`, `uq_artifact_lineage_source` / `uq_artifact_lineage_sourceless` conflict | `ValidationError` | Non-retryable; explicit pre-checks catch normal cases with DB constraints as defense in depth |
| Targeted write or transition row absent in `(tenant_id, scope_id)` | `NotFoundError` | Target absent; do not retry |
| `sources(source_id)` / `artifacts(artifact_id)` PK collision (`SQLITE_CONSTRAINT_PRIMARYKEY` / `SQLITE_CONSTRAINT_UNIQUE`) or lifecycle status precondition conflict | `ConflictError` | Concurrency/state conflict; reload and retry or abort |
| `SQLITE_BUSY` family, `SQLITE_LOCKED` family, `SQLITE_PROTOCOL`, read pool wait timeout, transient connection drop | `StorageError(retryable=True)` | Retryable infrastructure fault with machine-readable `reason` |
| `SQLITE_FULL`, `SQLITE_CORRUPT` family, `SQLITE_NOTADB`, `SQLITE_CANTOPEN`, `SQLITE_READONLY` family, `SQLITE_PERM`, `SQLITE_IOERR` family, `SQLITE_MISUSE`, migration version/gap/checksum mismatch, missing FTS5, corrupted non-finite vector | `StorageError(retryable=False)` | Non-retryable infrastructure fault with machine-readable `reason` |
| All other unmapped `sqlite3.Error` / `aiosqlite.Error` | `StorageError(retryable=False)` | Fail-Closed default catch-all; never leak raw driver errors |

### 3. Zero-Dictionary Deterministic CJK + ASCII FTS5 and Exact `ScopeFilter` Prefix Matching

#### Zero-Dictionary Cross-Language Tokenization Specification

To achieve deterministic tokenization with zero external dictionaries, zero native C extensions, and zero drift across SQLite releases, LociMem combines application-level pre-tokenization with FTS5 `tokenize = 'ascii'`, avoiding `unicode61`'s dependence on SQLite's bundled Unicode version. ASCII and fixed CJK ranges are 100% version-invariant across languages, while rare scripts in other languages rely on the host runtime's Unicode `L`/`N` general-category tables:

1. **Fullwidth ASCII folding and 1-to-1 simple lowercasing:** Map `U+FF10..U+FF19` → `'0'..'9'`, `U+FF21..U+FF3A` and `U+FF41..U+FF5A` → `'a'..'z'`, and `U+0041..U+005A` → `'a'..'z'`, avoiding Unicode-version-dependent NFKC. Non-ASCII letters use Unicode 1-to-1 Simple Lowercase, explicitly mapping `U+0130 → 'i'` without multi-codepoint `'i\u0307'` expansion, eliminating Python/Rust vs. Go inverted-index divergence.
2. **Character classification (exact closed ranges):**
   - **`CJK`:** `U+3400..U+4DBF` (Extension A), `U+4E00..U+9FFF` (Unified Ideographs), `U+F900..U+FAFF` (Compatibility Ideographs), `U+20000..U+2A6DF` (Extension B), `U+3040..U+309F` (Hiragana), `U+30A0..U+30FF` (Katakana), `U+AC00..U+D7AF` (Hangul Syllables); explicitly excluding `U+3000..U+303F`, fullwidth punctuation, and halfwidth katakana `U+FF66..U+FF9F`, while rare CJK Extensions C–I fall into `WORD` as single tokens without bigrams.
   - **`WORD`:** Folded ASCII `'a'..'z'` / `'0'..'9'` together with codepoints `>= U+0080` outside `CJK`, `U+3000..U+303F`, and `U+FF00..U+FFEF` whose Unicode General Category starts with `L` or `N`, merged into contiguous runs so accented Latin words such as `café`, `naïve`, and `résumé` stay intact without splitting at diacritics and causing false positives.
   - **Separators:** All remaining characters—whitespace, punctuation, symbols, `_`/`-`/`.`, and `Cc`/`Cf` control and BiDi characters—act as token boundaries and are discarded.
3. **Index-time vs. query-time emission rules:**

| Contiguous Run | Index Time (`tokenize_for_index`) | Query Time (`tokenize_for_query`) | Rationale |
| :--- | :--- | :--- | :--- |
| `WORD` run `w` | `[w]` | `[w]` | Exact match on English, accented Latin, versions, numbers, and other scripts; `_`/`-`/`.` split runs naturally and mixed CJK/ASCII (e.g., `Python3学习`) splits cleanly at the `WORD`/`CJK` boundary |
| `CJK` run (`n == 1`) | `[c_0]` | `[c_0]` | Preserves recall for single-character CJK terms (e.g., `"猫"`, `"茶"`) |
| `CJK` run (`n >= 2`) | All unigrams `c_i` (`0 <= i < n`) **and** all bigrams `c_i c_{i+1}` (`0 <= i < n - 1`) | Bigrams `c_i c_{i+1}` (`0 <= i < n - 1`) **only** | Dual index emission supports single-character lookups; bigram-only multi-character queries suppress high-frequency single-character noise (`"的"`, `"了"`, `"在"`) |

Emitted tokens are joined by single ASCII space `0x20` into FTS5 columns. Because `tokenize = 'ascii'` treats all bytes `>= 0x80` as token characters and splits strictly on `0x20`, inverted-index terms mirror the emitted sequence exactly.

#### Safe Query Escaping and Raw-Source Index Synchronization

- **Error-free query escaping:** Deduplicate `tokenize_for_query(request.query)` tokens in first-seen order and cap at `MAX_QUERY_TOKENS = 64`. Because emitted tokens contain no punctuation or quotes, wrap every token as `"<token>"` and join with ` OR `; FTS5 reserved keywords `AND`/`OR`/`NOT`/`NEAR` become lowercased quoted string literals and never cause syntax errors. If input contains only punctuation, whitespace, or emoji yielding 0 tokens, skip FTS5 `MATCH` cleanly, returning zero lexical candidates with no exception.
- **Whitelisted sync insert and delete:** `append_source` inserts into `sources_fts` + `sources_fts_map` only when `role == 'user' AND sender_trust_tier > 0`; `prune_unreferenced_sources` and `purge_scopes` delete `sources_fts` and map rows in O(log N) via `sources_fts_map.fts_rowid` inside the same write transaction. `artifacts_fts` is written only on `commit_artifacts` and deleted only on `purge_scopes`; soft-retired and superseded entries remain indexed while standard recall filters active state via `JOIN artifacts`, enabling zero-rebuild `restore_artifact` and preserving future historical audit searchability.

#### Literal Byte-Prefix Range Queries for `ScopeFilter.scope_prefixes`

Every canonical `scope_prefix` consists exclusively of RFC 3986 unreserved ASCII characters and uppercase `%XX` escapes and always ends with a single ASCII `':'` (byte `0x3A`). Define the literal exclusive upper bound `upper_bound(prefix) = prefix[:-1] + ';'`, incrementing trailing byte `0x3A` to consecutive byte `0x3B`. Under SQLite's default `BINARY` collation, `scope_id >= prefix AND scope_id < upper_bound(prefix)` is strictly equivalent to literal byte-prefix matching, eliminating unescaped `LIKE` `%`/`_` wildcard leaks; because valid `scope_id` values never end with `:`, a bare prefix never falsely matches itself.

Because SQLite's planner degrades `WHERE tenant_id = ? AND (scope_id IN (...) OR (scope_id >= ? AND scope_id < ?))` to a broad `(tenant_id=?)` full-tenant scan, query generation normalizes `ScopeFilter` first by deduplicating and pruning exact scopes or narrower prefixes already subsumed by a broader prefix, then combines the `exact_scopes` arm with each `scope_prefix` arm using `UNION ALL`, or `UNION` if unnormalized. Every arm reliably hits `(tenant_id=? AND scope_id=?)` or `(tenant_id=? AND scope_id>? AND scope_id<?)` B-tree range seeks, decoupling latency from unrelated groups in the same tenant.

### 4. Four-Stage `SearchIndex.search` Hybrid Pipeline and Optional `sqlite-vec` Boundary

#### Four-Stage Hybrid Retrieval Pipeline

After validating `SearchRequest`, if `not request.query.strip()` and `request.query_embedding is None`, immediately return an empty `SearchResponse(hits=[], total_candidates=0, capped_hits=0, latencies_ms=...)`. Otherwise execute strictly in four stages:

| Stage | Execution Logic and Hard Invariants |
| :--- | :--- |
| **1. Pre-filter, dual-channel scoring, decay, and dedup** | Inside a short WAL read snapshot: (1) Artifact channel filters via `idx_artifacts_active_scope` by `scope_filter`, `status = 'active'`, `superseded_by IS NULL`, and optional `request.families`; raw-source fallback runs only when `include_sources=True` under the strict raw whitelist, and **`families` never filters raw sources**. (2) Lexical channel queries `artifacts_fts` with `bm25(artifacts_fts, 0.0, 0.0, 0.0, w_title, w_summary)` and queries `sources_fts` when enabled, converting SQLite's negative `bm25` into a monotonic non-negative normalized score. (3) When `query_embedding` is present, read matching `vector_blob` rows for active valid artifacts within the same WAL snapshot where `embedding_fingerprint` matches and `vector_dim * 4 == len(query_embedding.vector)`; missing vectors or fingerprint/dimension mismatches degrade cleanly to lexical search without error. **After closing the SQLite read transaction**, offload exact `numpy` dot product `matrix @ query_vec` via `asyncio.to_thread`; any corrupted non-finite vector or dot product fails closed with `StorageError(retryable=False)`, while valid scores clamp to `[-1.0, 1.0]`. (4) Compute decay strictly from `request.now`: `1.0` for `none`, and soft ranking decay from `age_days = max(0.0, (now_us - COALESCE(last_accessed_at_us, created_at_us)) / 86_400_000_000.0)` modulated by `strength` for `episodic`; fuse into finite `score` and body-free numeric `score_breakdown`. (5) Deduplicate lexical and vector hits by canonical `ref`, hydrate sorted `origin_sender_ids`, sanitize raw-source previews by folding line breaks for `title`, normalizing `\n` for `summary`, stripping `Cc`/`Cf`, and truncating on UTF-8 codepoint boundaries to `<= 256` / `<= 4096` bytes while skipping any malformed hit that sanitizes to empty, and record deduplicated total as `total_candidates`. |
| **2. Global deterministic sort** | Sort all `total_candidates` candidates by score descending, tie-broken by ascending raw UTF-8 byte order of canonical `ref`, i.e., `(-score, ref.encode("utf-8"))`. |
| **3. Pre-truncation sequential `max_per_sender`** | Scan Stage 2 hits sequentially: when `max_per_sender` is set and `hit.trust_tier == TrustTier.member`, skip and increment `capped_hits += 1` without consuming `limit` so later hits backfill if any speaker in `hit.origin_sender_ids` reached the cap; otherwise accept and increment counts by `+1` for every speaker in `hit.origin_sender_ids`. `scope_admin` and `system` hits are exempt and do not consume `member` slots. |
| **4. Early truncation and body-free telemetry** | Stop scanning once accepted hits reach `request.limit`, always satisfying `total_candidates >= len(hits) + capped_hits`, record body-free non-negative finite `latencies_ms`, and return `SearchResponse`. |

#### Internal Replacement Boundary for Optional `sqlite-vec` Acceleration

- **Zero-extension default with no application-level vector cache:** Defaults strictly to `aiosqlite`, `numpy`, and `pydantic` with zero compiled SQLite extensions and no application-level in-memory vector cache outside SQLite WAL, guaranteeing native cross-process WAL snapshot consistency and zero purge resurrection.
- **Internal strategy boundary (`locimem[vec]`):** Enabling the internal `VectorSearchStrategy` backed by `sqlite-vec` for large single-scope corpora (tens of thousands of rows) uses `vec0` C-level SIMD scans to eliminate SQLite-to-Python `BLOB` copying and enforces four red lines:
  1. `vec0` mutations run inside the same `BEGIN IMMEDIATE` write transaction of `SQLiteMemoryStore` without ever bypassing `MemoryStore` transactions: inserting on `commit_artifacts`, deleting on `purge_scopes`, and retaining on `retire_artifact` / `restore_artifact`.
  2. `artifact_embeddings` remains the sole cross-language ABI source of truth while `vec0` is strictly a rebuildable projection per `(embedding_fingerprint, vector_dim)`; runtimes without `sqlite-vec` fall back losslessly to `numpy` exact search.
  3. `vec0` candidates are always re-verified against `artifacts` and `artifact_embeddings` for `ScopeFilter`, active validity, `families`, `embedding_fingerprint`, and `vector_dim`.
  4. Only Stage 1 vector scoring swaps out while Stages 2–4 remain unchanged.

### 5. Acceptance Principles

All backend invariants are verified black-box through public `MemoryStore`, `SearchIndex`, and `IMScopePolicy` APIs against real temporary-file SQLite databases, never substituting in-memory mocks for WAL or file locking, covering raw `sqlite3` `STRICT` enforcement, migration checksum guards, concurrent conflicts, physical purge guards, zero-`ANALYZE` `EXPLAIN QUERY PLAN` index hits, and zero-text checks on `latencies_ms` and `score_breakdown`.

## Drawbacks

- **Pre-tokenized index footprint:** Storing whitespace-separated pre-tokenized text in `sources_fts` and `artifacts_fts` plus two 4-column deletion map tables increases full-text index size by roughly 1.5x–2.5x relative to raw text, mitigated by periodic `prune_unreferenced_sources`.
- **Single-writer serialization ceiling:** Serializing all in-process writes through one queue foregoes concurrent multi-threaded writers, though SQLite WAL itself allows only one writer at a time and serialization eliminates lock-contention jitter while easily covering typical IM workloads.
- **Dictionary-free query bigram recall trade-off:** Emitting only bigrams for multi-character CJK query runs sharply suppresses stop-character noise at a small recall cost for rare typo-ridden partial matches, complemented by vector search and evaluated on CJK suites in `eval/`.
- **Linear scan ceiling for exact cosine in huge single scopes:** Default cache-free `numpy` exact cosine scales linearly with active vectors in one scope; exceeding tens of thousands of active vectors in a single scope requires optional `sqlite-vec` or offline consolidation pruning.

## Rationale and Alternatives

- **Application-level in-memory vector cache (with seqlock / `PRAGMA data_version` invalidation) — rejected:** Benchmarks on 1536-dim `float32` vectors show 100–5,000 active memories in one scope finish in 0.11–18 ms directly from SQLite Page Cache + `numpy`, dwarfed by embedding/LLM network latency. Maintaining a second mutable matrix cache outside SQLite WAL adds heavy RAM footprint and exposes purge-resurrection races because `PRAGMA data_version` is connection-local, increments on in-process writes, and prefix scopes are unknown before pinning a WAL snapshot. Relying directly on SQLite WAL snapshots is both simpler and safer.
- **27-character fixed-width ISO 8601 `TEXT` timestamps — rejected:** While readable in raw `sqlite3` CLI sessions, 27-byte text bloats B-tree indexes (vs. 8-byte integers), risks fractional-digit or timezone-suffix formatting drift, and requires parsing to compute `episodic` decay ages; signed 64-bit integer microseconds (`*_us`) win on index compactness, exact instant comparison, and cross-language uniformity.
- **External-content FTS5 (`content=`) or unmapped linear deletion — rejected:** External-content FTS5 requires supplying byte-exact old tokenized text on delete, making cross-language writers fragile and prone to inverted-index corruption; unmapped `DELETE FROM sources_fts WHERE source_id = ?` triggers full table scans blocking the single writer. Standard FTS5 paired with 4-column `*_fts_map` preserves standard SQL safety, O(log N) indexed deletes, and zero FTS5 leakage into core tables.
- **SQLite `unicode61` / `trigram` or third-party `jieba` segmentation — rejected:** `unicode61` cannot segment contiguous CJK and drifts with SQLite's bundled Unicode version; `trigram` misses high-frequency 1- and 2-character CJK terms and bloats indexes; `jieba` breaks zero-dependency deployment and cross-language parity. Unigram/bigram pre-tokenization with `tokenize = 'ascii'` is dependency-free and deterministic.
- **Separate vector database (Qdrant / Milvus / Chroma) — rejected:** Adds external process operations and dual-write eventual-consistency windows that break atomic `purge_scopes` isolation; single-file SQLite with optional internal `sqlite-vec` preserves ACID isolation while retaining large-corpus scalability.

## Prior Art

- **SQLite WAL, transaction isolation, and `BEGIN IMMEDIATE`:** [SQLite Write-Ahead Logging](https://www.sqlite.org/wal.html), [SQLite Transactions](https://www.sqlite.org/lang_transaction.html)
- **SQLite `STRICT` tables and foreign keys:** [SQLite STRICT Tables](https://www.sqlite.org/stricttables.html), [SQLite Foreign Key Support](https://www.sqlite.org/foreignkeys.html)
- **SQLite FTS5 virtual tables and `bm25()`:** [SQLite FTS5 Extension](https://www.sqlite.org/fts5.html)
- **Optional SQLite vector search extension:** [sqlite-vec](https://github.com/asg017/sqlite-vec)

## Unresolved Questions

- **Ranking and decay hyperparameter calibration:** The Section 4 Stage 1 lexical/vector fusion weights, `artifacts_fts` column weights (`w_title`, `w_summary`) and BM25 normalization scale, `episodic` decay half-life, raw-source fallback weight, and vector cosine floor remain uncalibrated provisional placeholders requiring apples-to-apples A/B calibration against both the current baseline and raw-source retrieval baseline in `eval/`.

## Future Possibilities

- Incremental forward migrations (`schema_migrations.version >= 2`) adding optional `GraphStore` relation tables, offline consolidation tables, and structured observability tables within the same storage backend after `eval/` ablation validation.
- Zero-application-change activation of the internal `locimem[vec]` (`sqlite-vec`) or true ANN accelerator strategy when massive single-group corpora exceed exact-cosine latency budgets, validated by `eval/` recall and P95 latency evidence.
