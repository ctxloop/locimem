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
