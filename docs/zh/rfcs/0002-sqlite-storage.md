[English](../../en/rfcs/0002-sqlite-storage.md) · 中文

# RFC 0002：SQLite 存储与混合检索

- **提案标识（Proposal Name）**：`sqlite_storage`
- **发起日期（Start Date）**：`2027-01-01`
- **状态（Status）**：`Accepted`
- **RFC PR**：*（发起 PR 后补充链接）*
- **关联 Issue（Tracking Issue）**：*（可选）*

## 概要

本提案定义 **LociMem** 默认嵌入式单文件 SQLite 存储与检索后端的完整工程契约，涵盖跨语言 SQLite Schema ABI、`aiosqlite` 异步单写队列与短读快照并发模型、单一 `MemoryStore` 全部 12 个方法的事务原子边界与确定性错误映射、零词典确定性 CJK + ASCII FTS5 索引、`ScopeFilter` 字面字节前缀区间查询、`SearchIndex.search` 四阶段混合检索流水线及可选 `sqlite-vec` 内部加速边界，在零聊天宿主耦合、零外部服务与零默认原生 C 扩展的前提下确立持久化与检索不变量。

## 动机

将多租户四象限长期记忆引擎直接落盘到嵌入式单文件 SQLite 普遍面临五类失效风险：

1. **跨语言 Schema ABI 漂移：** 在 SQLite 中混用语言私有序列化（如 `pickle`）、对文本枚举按字典序做 SQL 大小比较导致信任秩失真（如 `'system' < 'untrusted'`）、写入变宽 ISO 时间字符串或依赖特定版本的分词扩展，会阻断 Rust、Go、TypeScript 等非 Python 运行时安全读写同一数据库文件。
2. **异步单文件写锁死锁与热路径阻塞：** 在 `aiosqlite` 默认隐式事务模式下，并发 `BEGIN DEFERRED` 读后升级为写会立即触发 `SQLITE_BUSY` 且绕过 `busy_timeout`；长读事务或在主异步事件循环上执行向量矩阵点积会阻碍 WAL checkpoint 并拖慢在线响应。
3. **存储与检索失步及额外缓存状态漂移：** 将 `MemoryStore` 与 `SearchIndex` 分离维护，或在 SQLite MVCC 之外再引入易失同步的应用层向量缓存，会导致写入不可见或已清除数据残留复活。
4. **`LIKE` 通配符越权与全租户扫描：** 用未转义 `LIKE` 匹配 `ScopeFilter.scope_prefixes` 会引入 `%`/`_` 越权漏洞；直接用 `OR` 拼接精确 Scope 与前缀条件会让 SQLite 退化为全租户索引扫描，随无关群聊增长出现延迟抖动。
5. **中文检索重依赖与输入语法崩溃：** 引入第三方中文分词词典或原生 C 扩展破坏单文件零依赖部署且难以跨语言复现；未转义的用户标点或 FTS5 保留词（`AND`、`OR`、`NOT`、`NEAR`）会直接导致查询报错。

本提案在编写任何 SQLite 存储实现代码之前，先在 Schema ABI、事务并发与混合检索层确立这些不变量。

## 使用层说明

### 核心概念与运行方式

- **跨语言 SQLite Storage ABI 与显式迁移：** 单文件数据库仅用 SQLite `STRICT` 标准列类型、小写 UUIDv7 主键、整型 `trust_tier` 秩（`0..3`）、有符号 64 位整数微秒时间戳（`*_us`）、严格 UTF-8 JSON 与小端 L2 归一化 `float32` BLOB。初始化时校验 SQLite 版本与 FTS5，单事务核对 `schema_migrations` 连续前缀与 `PRAGMA user_version` 后前向迁移；遇高版本、版本缺口或校验和篡改立即 Fail-Closed。
- **单写队列与短读快照：** 全部写操作经进程内异步单写队列在专用写连接（`isolation_level=None`）上执行显式 `BEGIN IMMEDIATE`；读操作在独立只读连接池（`PRAGMA query_only = ON`）上执行显式 `BEGIN DEFERRED` 短快照，并在卸载 `numpy` 计算前结束读事务。
- **同事务读写立面与零应用层向量缓存：** 位于 `src/locimem/storage/` 的单一 `SQLiteMemoryStore` 同时实现 `MemoryStore` 与 `SearchIndex`，变更同事务立即可见；复用 SQLite Page Cache + WAL 快照而不维护脱离 WAL 的内存向量缓存，天然杜绝跨进程清除复活；零 IM 语义、零宿主对象、零 LLM 回调、数据与检索路径零系统墙钟读取。
- **零词典确定性 CJK + ASCII FTS5：** 应用层按固定 Unicode 区间做规则化 unigram/bigram 预分词并配合 FTS5 `tokenize = 'ascii'`，零外部词典与原生扩展，跨语言、跨 SQLite 版本产出一致。

### 存储表职责总览

| 表 / 虚表 | 主键 | 职责与隔离边界 |
| :--- | :--- | :--- |
| `schema_migrations` | `version`（`INTEGER`） | 引导建表维护的显式前向 SQL 迁移账本与 SHA-256 校验和，与 `PRAGMA user_version` 同步 |
| `sources` | `source_id`（UUIDv7） | 不可变原始聊天输入记录，含四态抽取状态 `processed_state` |
| `artifacts` | `artifact_id`（UUIDv7） | 扁平不可变派生记忆，含三层内容字段（`title`、`summary`、`detail_json`）、双时态、生命周期状态与强度 |
| `artifact_lineage` | `lineage_id`（内部 UUIDv7） | 证据与归因溯源链，继承所属 `(tenant_id, scope_id)` 并按有源/无源分别强制唯一 |
| `artifact_embeddings` | `artifact_id`（UUIDv7） | 唯一跨语言向量 ABI 事实源，保存指纹、维度与小端 L2 归一化 `float32` BLOB |
| `sources_fts` / `sources_fts_map` | FTS5 内部行号 / `source_id` | 白名单原文预分词倒排索引及内部 O(log N) 删除映射 |
| `artifacts_fts` / `artifacts_fts_map` | FTS5 内部行号 / `artifact_id` | 制品 `title`/`summary` 预分词倒排索引及内部 O(log N) 删除映射 |

## 技术设计说明

### 1. 跨语言 SQLite Schema ABI

#### 物理类型、编码与零宿主边界不变量

存储与检索层**严禁**解析或硬编码 `dm:`、`group:`、`persona:` 字符串规则，不接收聊天宿主对象或 LLM 回调。全部 12 个 `MemoryStore` 方法与 `SearchIndex.search` 均**绝不**读取系统墙钟，包括 `datetime.now`、`time.time`、`CURRENT_TIMESTAMP` 与 `unixepoch('now')`；时间基准一律由调用方经 `now`、`created_at`、`valid_from`、`accessed_at`、`since`、`older_than` 显式传入。**唯一例外**是启动 DDL 迁移写入纯运维审计字段 `schema_migrations.applied_at_us` 时直接使用当前 UTC 时间，且该字段不参与任何业务逻辑、查询或回放。持久化值类型严格限定如下：

| 逻辑概念 | SQLite 物理类型 | 跨语言编码与不变量 |
| :--- | :--- | :--- |
| 持久化实体主键（`source_id`、`artifact_id`、`lineage_id`） | `TEXT` | RFC 9562 小写连字符 36 字节 UTF-8 UUIDv7；SQLite `rowid` 严禁暴露至公开模型、接口、日志或业务外键 |
| 信任层级（`trust_tier`、`sender_trust_tier`、`origin_trust_tier`） | `INTEGER` | 整型秩：`0=untrusted`、`1=member`、`2=scope_admin`、`3=system`；SQL 大小比较仅作用于该整型秩，严禁对文本枚举做 `<`/`>` 比较 |
| 带时区 UTC 时间戳（`*_us`） | `INTEGER` | 相对 Unix 纪元 `1970-01-01T00:00:00Z` 的有符号 64 位整数微秒数（`int64`），合法闭区间 `[-62135596800000000, 253402300799999999]`，对应 `0001-01-01T00:00:00.000000Z` 至 `9999-12-31T23:59:59.999999Z`，支持 SQL 瞬时序精确比较、排序与差值计算 |
| 结构化 JSON 容器（`metadata_json`、`detail_json`） | `TEXT` | RFC 8259 严格 UTF-8 JSON 对象文本；禁止 `NaN`、`Infinity`、孤立 UTF-16 代理项及 `pickle` 等语言绑定序列化 |
| 嵌入向量（`vector_blob`） | `BLOB` | 连续小端 IEEE-754 `float32` 字节串，满足 `LENGTH(vector_blob) = vector_dim * 4`、`vector_dim >= 1`，分量有限且按 `float64` 累加的 L2 范数满足 `|norm - 1.0| <= 1e-3` |
| 字符串排序与 UTF-8 字节硬上限 | `TEXT`（`BINARY`） | 全表采用默认 `BINARY` 排序规则，即区分大小写原始 UTF-8 字节序；所有 `CHECK` 字节上限统一使用兼容 SQLite 3.37+ 的 `LENGTH(CAST(col AS BLOB))`，具体上限见 [RFC 0001](0001-core-model.md) 第 1 节与下方 DDL |

**UTC 微秒整数精确转换：** 严禁使用浮点 `int(dt.timestamp() * 1_000_000)`：IEEE-754 双精度仅 53 位尾数，在远期年份会产生 1 µs 舍入漂移。编解码必须采用纯整数算术：`delta = dt_utc - 1970-01-01T00:00:00Z`、`ts_us = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds`，反向 `dt_utc = 1970-01-01T00:00:00Z + timedelta(microseconds=ts_us)`。

#### SQLite 最低版本与 PRAGMA 基线

- **最低 SQLite 版本：** `>= 3.37.0` 且编译启用 `ENABLE_FTS5`，以支持 `STRICT` 表、表达式唯一索引、部分索引、行值元组比较、UPSERT 与内置 FTS5；初始化时显式校验版本与 FTS5 可用性，不满足立即抛出 `StorageError(retryable=False)`。
- **连接初始化基线：** 所有写连接与读连接打开后进入使用前**必须**应用以下设置；写连接优雅关闭前须额外执行一次 `PRAGMA optimize` 维护统计信息：

| PRAGMA / 驱动选项 | 写连接 | 读连接 | 契约作用 |
| :--- | :--- | :--- | :--- |
| `isolation_level` | `None` | `None` | 关闭驱动隐式事务，由存储层显式控制 `BEGIN IMMEDIATE`、`BEGIN DEFERRED`、`COMMIT` 与 `ROLLBACK` |
| `PRAGMA journal_mode` | `WAL` | *(继承库设置)* | 支持单写并发多读快照，降低读写互相阻塞 |
| `PRAGMA foreign_keys` | `ON` | `ON` | SQLite 按连接生效，强制校验全部复合外键 |
| `PRAGMA busy_timeout` | `5000`（可配 `>= 1`） | `5000`（可配 `>= 1`） | 跨进程或 checkpoint 瞬时锁等待毫秒上限，配合 `BEGIN IMMEDIATE` 避免立即失败 |
| `PRAGMA synchronous` | `NORMAL`（可选 `FULL`） | *(继承)* | WAL 模式标准安全持久化等级，避免每事务额外 fsync |
| `PRAGMA temp_store` | `MEMORY` | `MEMORY` | 排序与中间集合驻留内存 |
| `PRAGMA cache_size` | `-16000`（约 16 MiB） | `-16000` | 控制 SQLite 页面缓存内存上限 |
| `PRAGMA wal_autocheckpoint` | `1000` | *(继承)* | 约 4 MiB 自动触发被动 checkpoint，防止 WAL 无限增长 |
| `PRAGMA trusted_schema` | `OFF` | `OFF` | 安全加固，阻断不可信库内视图或触发器滥用 |
| `PRAGMA recursive_triggers` | `OFF` | `OFF` | 核心 Schema 零触发器，行为确定 |
| `PRAGMA query_only` | `OFF` | `ON` | 内核层保证读连接绝对只读 |

#### 完整 SQLite Schema ABI DDL

除 FTS5 虚表外，全部常规表启用 `STRICT`。SQLite `STRICT` 表会静默执行无损标量强转（如 `123 → '123'`、`'456' → 456`），仅硬拒不可无损转换类型，因此严格类型仍须由应用边界模型共同保障。

全部外键统一采用 **`ON DELETE NO ACTION`**，严禁 `ON DELETE CASCADE` 与 `ON DELETE SET NULL`。不选 `ON DELETE RESTRICT` 是因为 SQLite 在单条 `DELETE` 中按行即时校验 `RESTRICT`，批量删除含自引用 `superseded_by` 链的 `artifacts` 会因 B-tree 扫描顺序误报冲突；`ON DELETE NO ACTION` 既不级联也不置空，而在语句结束时统一校验无悬空引用——整批清除完整边界一次通过，残缺删除留下悬空引用则立即触发 `SQLITE_CONSTRAINT_FOREIGNKEY`。

**引导表 DDL（启动前建表，不计入 `version = 1` 迁移正文）：**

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

**初始迁移 DDL（`version = 1`，`name = 'initial_schema'`）：**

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

- **复合外键、双部分唯一索引与精简热路径索引设计：**
  - SQLite 复合外键遵循 `MATCH SIMPLE`——当 `source_id IS NULL` 时 `(tenant_id, source_id)` 自动放行，一旦 `source_id IS NOT NULL` 即强制校验目标原文属于同一 `tenant_id`；`superseded_by` 强制校验目标制品属于同一 `(tenant_id, scope_id)`，并由部分索引 `idx_artifacts_superseded_by` 避免硬删 `artifacts` 时的 O(N²) 外键校验退化。
  - `uq_artifact_lineage_source` 与 `uq_artifact_lineage_sourceless` 分别强制同一 `artifact_id` 内非空 `source_id` 不重复、无源归因按 `origin_sender_id` 不重复。
  - 仅保留高频热路径与外键硬依赖索引，保证零 `ANALYZE`、零 `INDEXED BY` 下稳定命中索引并降低写放大：
    - `sources` 仅对活跃待抽取队列建部分索引 `idx_sources_pending_queue`，终态清理复用 `UNIQUE (tenant_id, scope_id, source_id)`。
    - `artifacts` 精简 `idx_artifacts_active_scope` 为 `(tenant_id, scope_id, family)`，不设前导列重叠的冗余全表索引。
    - `artifact_lineage` 设 `(tenant_id, artifact_id, scope_id, origin_sender_id)` 支撑 `search` 批量水合、`get_artifact` 无排序覆盖与外键校验，设 `(tenant_id, origin_sender_id, scope_id, artifact_id)` 支撑精确与前缀 `count_recent_writes`。
    - `artifact_embeddings` 检索与硬删复用主键 `(artifact_id)`。
  - `idx_artifact_embeddings_fp_dim` 显式携带 `tenant_id`，隔离不同租户的向量指纹与维度命名空间，避免新指纹或新租户写入时全表扫描向量 BLOB。
  - `sources_fts_map.fts_rowid` 与 `artifacts_fts_map.fts_rowid` 仅作 FTS5 内部删除句柄，绝不对外暴露；该值由 FTS5 `lastrowid` 单调分配，因 `*_content` 影子表使用显式 `INTEGER PRIMARY KEY` 而跨 `VACUUM` 保持不变。`purge_scopes` 经父表 `UNIQUE (tenant_id, scope_id, ...)` 唯一索引关联子表主键删除，无需为映射表额外维护 `*_scope` 二级索引。
- **物理外键删除顺序（先子后父）：** 任何物理硬删必须严格遵循 `artifacts_fts → artifacts_fts_map → sources_fts → sources_fts_map → artifact_embeddings → artifact_lineage → artifacts → sources` 顺序，确保零外键冲突。

#### 显式 Schema 迁移策略

- **前向有序 SQL 迁移与跨语言校验和口径：** 初始迁移编号为 `version = 1`；每次 Schema 演进对应一份不可变编号脚本 `(version, name, sql)`，不引入 SQLAlchemy 或 ORM 反射层。`checksum` 严格定义为将 `sql` 文本的全部 `\r\n`/`\r` 规范化为 `\n` 并去除首尾空白后的 UTF-8 字节串的 64 字符小写 SHA-256，确保跨语言共享同一份不可变 SQL 迁移文本时不受平台换行符漂移影响。
- **启动原子升级与 Fail-Closed 门禁：** 写连接获取单写锁并执行 `BEGIN IMMEDIATE`，建引导表 `schema_migrations` 后按 `version ASC` 读取全表及 `PRAGMA user_version`（设已应用行数为 `n`）：
  - 校验已应用版本号严格构成连续前缀 `1..n`、`n == PRAGMA user_version <= 代码最高版本号`，且每条 `(version, name, checksum)` 与代码清单逐一相等；任一失配立即 `ROLLBACK` 并抛 `StorageError(retryable=False)`。
  - 校验通过后按序执行 `n + 1..max_version` 待应用迁移，写入 `schema_migrations` 并更新 `PRAGMA user_version = <version>` 后 `COMMIT`。

### 2. `aiosqlite` 并发模型与单一 `MemoryStore` 的事务契约

#### 连接拓扑、事务边界与任务取消透传

- **异步单写队列与显式 `BEGIN IMMEDIATE`：** 全部 8 个写方法经进程内唯一 `asyncio.Lock` 单写队列串行访问唯一写连接，每次写入显式执行 `BEGIN IMMEDIATE` → SQL 校验与变更 → `COMMIT`，失败则 `ROLLBACK`。使用 `BEGIN IMMEDIATE` 预先获取 `RESERVED` 锁，避免读升级写绕过 `busy_timeout` 立即失败；写事务 `COMMIT` 后对后续 `SearchIndex.search` 立即可见。
- **独立只读连接池与短读快照：** 全部 4 个只读方法与 `SearchIndex.search` 从有界只读连接池借用连接，显式开启 `BEGIN DEFERRED` 完成同快照查询后**立即结束读事务**并归还连接。`SearchIndex.search` 在关闭读事务之后再经 `asyncio.to_thread` 卸载 `numpy` 计算，绝不持有长 WAL 读标记阻碍 checkpoint，也绝不阻塞主事件循环。
- **任务取消透传（`asyncio.CancelledError`）：** 错误转换路径仅捕获 `Exception`，严禁捕获 `BaseException`。若协程在未提交事务内被取消，清理块以 `asyncio.shield` 包裹单条 `ROLLBACK`；若清理期间再次收到取消而无法确认 `ROLLBACK` 完成，必须直接关闭并丢弃受污染连接以按需重建，严禁归还连接池或遗留脏写连接，释放锁后**无条件原样透传 `asyncio.CancelledError`**，绝不包装为 `StorageError` 或将原文置 `failed`。

#### `MemoryStore` 事务契约

| 方法 | 事务模式 | SQL 校验顺序与原子边界 |
| :--- | :--- | :--- |
| `append_source` | 写 `BEGIN IMMEDIATE` | 校验并强制非白名单落盘 `processed_state = 'skipped'`，`INSERT INTO sources`，仅白名单原文预分词写入 `sources_fts` + `sources_fts_map` |
| `get_artifact` | 读 `BEGIN DEFERRED` | 同快照查 `artifacts` + `artifact_lineage`，按 `COLLATE BINARY ASC` 去重输出 `origin_sender_ids`；不存在或越权返 `None` |
| `count_recent_writes` | 读 `BEGIN DEFERRED` | 经 `idx_artifact_lineage_sender` 联查 `artifacts`，按 `scope_filter`、`a.created_at_us >= since_us`、`l.origin_sender_id = ?` 及可选 `a.trust_tier = ?` 统计 `COUNT(DISTINCT a.artifact_id)`，不按 `status` 或 `superseded_by` 过滤 |
| `commit_artifacts` | 写 `BEGIN IMMEDIATE` | 事务前完成边界模型校验，事务内按下方 SQLite 原子顺序执行 |
| `get_evidence` | 读 `BEGIN DEFERRED` | 畸形 `ref` 返 `None`；`FAMILY/ID` 同快照查 `artifacts`、`artifact_lineage` 与同 `scope_filter` 下白名单 `sources` 并按 `(created_at_us ASC, source_id BINARY ASC)` 排序；`source/{id}` 仅返同 `scope_filter` 白名单 `sources` |
| `record_explicit_access` | 写 `BEGIN IMMEDIATE` | 单条条件更新活跃有效行：`last_accessed_at_us = MAX(COALESCE(last_accessed_at_us, :accessed_at_us), :accessed_at_us)`，`strength` 封顶递增至 `max_strength`，命中 0 行安全无操作 |
| `retire_artifact` | 写 `BEGIN IMMEDIATE` | 校验存在（`NotFoundError`）与活跃有效态（`ConflictError`），置 `status = 'retired'`，原样保留 `superseded_by`、溯源、向量与 `artifacts_fts` |
| `list_pending_sources` | 读 `BEGIN DEFERRED` | 走 `idx_sources_pending_queue` 过滤白名单 `pending`（可选叠加 `scope_id = ?`），按 `(created_at_us ASC, source_id COLLATE BINARY ASC)` 取前 `limit` 条 |
| `update_source_state` | 写 `BEGIN IMMEDIATE` | 不存在时安全无操作；禁止 `assistant`/`untrusted` 改离 `skipped`（`ValidationError`）；更新 `processed_state` |
| `restore_artifact` | 写 `BEGIN IMMEDIATE` | 校验存在（`NotFoundError`）与 `status = 'retired' AND superseded_by IS NULL`（`ConflictError`），置 `status = 'active'` |
| `prune_unreferenced_sources` | 写 `BEGIN IMMEDIATE` | 借 `UNIQUE (tenant_id, scope_id, source_id)` 与全租户 `idx_artifact_lineage_tenant_source` `NOT EXISTS` 筛选过期终态无引用原文，分块或经事务内 `TEMP TABLE` 删 `sources_fts`、`sources_fts_map`、`sources` |
| `purge_scopes` | 写 `BEGIN IMMEDIATE` | ① **残缺守卫：** 检出边界外 `artifact_lineage` 引用边界内 `sources` 即 `ROLLBACK` 抛 `ValidationError`；② 按第 1 节先子后父 8 步原子硬删，返回硬删 `artifacts + sources` 总数 |

**`commit_artifacts(request)` SQLite 单事务执行顺序：** 业务规则遵循 [RFC 0001](0001-core-model.md) 第 2、5 节，事务内严格按以下三步执行。

1. **溯源与 `supersedes` 前置校验：** 核验全部非空 `source_id` 存在、`source.scope_id == item.source_scope_id`、白名单与归属精确一致及零例外防洗白，任一失配抛 `ValidationError`；核验全部 `supersedes` 为本批之前已持久化记录：缺行抛 `NotFoundError`，族或时间不符抛 `ValidationError`，非活跃有效抛 `ConflictError`。
2. **先插新制品再建自引用替代边：** 先 `INSERT INTO artifacts` 全部新行以满足自引用外键，再原子 `UPDATE artifacts SET superseded_by = :new_id WHERE ... AND status = 'active' AND superseded_by IS NULL` 并校验 `rowcount == 1`；旧条 `artifacts_fts` 原样保留。
3. **写溯源、同租户同指纹向量、FTS5 与 `mark_sources_processed`：** 生成 `lineage_id` 写 `artifact_lineage`；借 `idx_artifact_embeddings_fp_dim` 校验同 `request.tenant_id` 同 `embedding_fingerprint` 的 `vector_dim` 一致，失配抛 `ValidationError`，通过后写 `artifact_embeddings`；预分词写 `artifacts_fts` + `artifacts_fts_map`；核验并置 `mark_sources_processed` 白名单原文为 `processed` 后 `COMMIT`。

#### SQLite 驱动错误到领域异常的确定性映射

原生 `sqlite3.Error` / `aiosqlite.Error` 严禁穿透协议边界，统一按**数值 `sqlite_errorcode`** 与语句上下文映射。匹配时精确扩展码优先，其余按主错误码 `code & 0xFF` 归类；严禁依赖 `sqlite_errorname` 字符串，实测 Python 运行时对 `SQLITE_CONSTRAINT_DATATYPE = 3091` 返回 `'unknown'`：

| 底层异常 / SQLite 错误码 | 目标领域异常 | 调用语义 |
| :--- | :--- | :--- |
| `asyncio.CancelledError` | **原样透传** | 清理未提交事务后直接 `raise`，严禁包装 |
| 边界/业务前置校验失败、`SQLITE_CONSTRAINT_CHECK`、`SQLITE_CONSTRAINT_NOTNULL`、`SQLITE_CONSTRAINT_DATATYPE`（`3091`）、`SQLITE_CONSTRAINT_FOREIGNKEY`、`uq_artifact_lineage_source` / `uq_artifact_lineage_sourceless` 冲突 | `ValidationError` | 不可重试；常规路径在前置校验拦截，DB 约束作纵深兜底 |
| 定点写或状态变更目标在 `(tenant_id, scope_id)` 中缺失 | `NotFoundError` | 目标不存在，不重试 |
| `sources(source_id)` / `artifacts(artifact_id)` 主键冲突（`SQLITE_CONSTRAINT_PRIMARYKEY` / `SQLITE_CONSTRAINT_UNIQUE`）或生命周期状态前置条件冲突 | `ConflictError` | 并发或状态冲突，重读重试或中止 |
| `SQLITE_BUSY` 家族、`SQLITE_LOCKED` 家族、`SQLITE_PROTOCOL`、只读连接池等待超时、瞬态连接中断 | `StorageError(retryable=True)` | 可重试基础设施故障，附机器可读 `reason` |
| `SQLITE_FULL`、`SQLITE_CORRUPT` 家族、`SQLITE_NOTADB`、`SQLITE_CANTOPEN`、`SQLITE_READONLY` 家族、`SQLITE_PERM`、`SQLITE_IOERR` 家族、`SQLITE_MISUSE`、迁移版本/缺口/校验和失配、FTS5 不可用、损坏非有限向量 | `StorageError(retryable=False)` | 不可恢复基础设施故障，附机器可读 `reason` |
| 其余一切未列举 `sqlite3.Error` / `aiosqlite.Error` | `StorageError(retryable=False)` | Fail-Closed 默认兜底，严禁裸异常泄漏 |

### 3. 零词典确定性 CJK + ASCII FTS5 与 `ScopeFilter` 精确前缀匹配

#### 零词典跨语言分词规范

为在零第三方分词库、零原生 C 扩展与不同 SQLite 发行版下保持确定性分词，采用“应用层预分词 + FTS5 `tokenize = 'ascii'`”方案，规避 `unicode61` 随 SQLite 内嵌 Unicode 版本漂移。ASCII 与固定区间 CJK 100% 跨语言零版本漂移，其余语种的生僻字符分类依赖宿主运行时 Unicode `L`/`N` 类别表：

1. **全角 ASCII 折叠与单码位小写化：** 将 `U+FF10..U+FF19` 映射为 `'0'..'9'`、`U+FF21..U+FF3A` 与 `U+FF41..U+FF5A` 映射为 `'a'..'z'`、`U+0041..U+005A` 映射为 `'a'..'z'`，严禁使用随 Unicode 版本漂移的 NFKC。对非 ASCII 字母统一采用 Unicode 1-to-1 Simple Lowercase，显式特化 `U+0130 → 'i'` 并禁止多码位展开 `'i\u0307'`，消除 Python/Rust 与 Go 的倒排词项分歧。
2. **字符分类（精确闭区间）：**
   - **`CJK`：** `U+3400..U+4DBF`（扩展 A）、`U+4E00..U+9FFF`（基本汉字）、`U+F900..U+FAFF`（兼容汉字）、`U+20000..U+2A6DF`（扩展 B）、`U+3040..U+309F`（平假名）、`U+30A0..U+30FF`（片假名）、`U+AC00..U+D7AF`（韩文音节）；显式排除 `U+3000..U+303F` 与全角标点，有意排除半角片假名 `U+FF66..U+FF9F`，罕用汉字扩展 C–I 落入 `WORD` 做单字检索而不切 bigram。
   - **`WORD`：** 折叠后的 ASCII `'a'..'z'` / `'0'..'9'`，以及码位 `>= U+0080`、不在 `CJK` / `U+3000..U+303F` / `U+FF00..U+FFEF` 内且 Unicode 通用类别以 `L` 或 `N` 开头的字符；合并连续片段，避免将 `café`、`naïve`、`résumé` 等带重音拉丁词在变音符号处切碎产生假阳性。
   - **分隔符：** 其余全部字符——含空白、标点、符号、`_`/`-`/`.`、`Cc`/`Cf` 控制与 BiDi 字符——一律作为词边界丢弃。
3. **索引态与查询态产出规则：**

| 连续片段 | 索引态（`tokenize_for_index`） | 查询态（`tokenize_for_query`） | 契约理由 |
| :--- | :--- | :--- | :--- |
| `WORD` 片段 `w` | `[w]` | `[w]` | 英文、带重音拉丁词、版本号、数字及其他语种完整匹配；`_`/`-`/`.` 自然切分，中英混排（如 `Python3学习`）在 `WORD`/`CJK` 边界自然切分 |
| `CJK` 片段（长度 `n == 1`） | `[c_0]` | `[c_0]` | 保留单字词（如「猫」「茶」）召回 |
| `CJK` 片段（长度 `n >= 2`） | 全部 unigram `c_i`（`0 <= i < n`）**及**全部 bigram `c_i c_{i+1}`（`0 <= i < n - 1`） | **仅**全部 bigram `c_i c_{i+1}`（`0 <= i < n - 1`） | 索引双发支撑单字查询；查询多字词仅发 bigram 压制「的/了/在」单字噪声 |

产出 Token 以单个 ASCII 空格 `0x20` 拼接写入 FTS5 列。`tokenize = 'ascii'` 将全部 `>= 0x80` 字节视为词字符、仅在 `0x20` 处切分，倒排表词项与上述产出严格一致。

#### 查询安全转义与原文兜底同步维护

- **零报错安全转义：** 对 `tokenize_for_query(request.query)` 结果按首次出现顺序去重并截断至 `MAX_QUERY_TOKENS = 64`。所有 Token 均无标点与引号，统一包裹为 `"<token>"` 并以 ` OR ` 拼接；FTS5 保留词 `AND`/`OR`/`NOT`/`NEAR` 经小写与双引号包裹后按普通词项检索，绝不触发语法错误。若输入仅含标点、空白或表情导致产出 0 个 Token，直接跳过 FTS5 `MATCH`，返回空词法候选且不抛异常。
- **白名单同步写入与删除：** `append_source` 仅对 `role == 'user' AND sender_trust_tier > 0` 写入 `sources_fts` + `sources_fts_map`；`prune_unreferenced_sources` 与 `purge_scopes` 均在同写事务内借 `sources_fts_map.fts_rowid` 以 O(log N) 删除 `sources_fts` 与映射行。`artifacts_fts` 仅在 `commit_artifacts` 写入与 `purge_scopes` 删除；软退役与已替代条目保留索引行、常规召回由 `JOIN artifacts` 过滤活跃态，使 `restore_artifact` 零重构立即可检并保留未来历史审计检索能力。

#### `ScopeFilter.scope_prefixes` 字面字节前缀区间查询

每个合法 `scope_prefix` 仅由 RFC 3986 非保留 ASCII 字符与大写 `%XX` 组成，且必然以单个 ASCII `':'`（字节 `0x3A`）结尾。定义字面开区间上界 `upper_bound(prefix) = prefix[:-1] + ';'`，即将末尾字节 `0x3A` 递增为相邻字节 `0x3B`。在 SQLite 默认 `BINARY` 下，`scope_id >= prefix AND scope_id < upper_bound(prefix)` 与字面字节前缀匹配严格等价，彻底杜绝未转义 `LIKE` `%`/`_` 通配符漏洞；由于合法 `scope_id` 永不以 `:` 结尾，也不会误匹配裸前缀。

由于 SQLite 优化器对 `WHERE tenant_id = ? AND (scope_id IN (...) OR (scope_id >= ? AND scope_id < ?))` 会退化为仅按 `(tenant_id=?)` 扫描全租户，生成读/删 SQL 前须先归一化 `ScopeFilter`，去重并剔除已被宽前缀覆盖的冗余精确项与窄前缀，再对 `exact_scopes` 臂与每个 `scope_prefix` 臂采用 `UNION ALL`，未预消重时改用 `UNION`，使各臂稳定命中 `(tenant_id=? AND scope_id=?)` 与 `(tenant_id=? AND scope_id>? AND scope_id<?)` B-tree 范围索引，查询耗时与同租户无关群数量彻底解耦。

### 4. `SearchIndex.search` 四阶段混合检索流水线与可选 `sqlite-vec` 边界

#### 四阶段混合检索流水线

边界校验 `SearchRequest` 后，若 `not request.query.strip()` 且 `request.query_embedding is None`，直接返回空 `SearchResponse(hits=[], total_candidates=0, capped_hits=0, latencies_ms=...)`。否则严格按四阶段执行：

| 阶段 | 执行逻辑与硬不变量 |
| :--- | :--- |
| **① 预过滤、双通道打分、衰减与去重** | 在短 WAL 读快照内：① 制品通道经 `idx_artifacts_active_scope` 过滤 `scope_filter`、`status = 'active'`、`superseded_by IS NULL` 及可选 `request.families`；原文兜底仅在 `include_sources=True` 时启用并严格按白名单过滤，**`families` 绝不过滤原文**。② 词法通道以 `bm25(artifacts_fts, 0.0, 0.0, 0.0, w_title, w_summary)` 查询 `artifacts_fts`，启用原文兜底时同步查询 `sources_fts`，将 SQLite 负 `bm25` 转为非负单调归一化分。③ 当 `query_embedding` 非空时，在同 WAL 快照内按 `scope_filter`、`embedding_fingerprint` 相等且 `vector_dim * 4 == len(query_embedding.vector)` 读出活跃有效制品的 `vector_blob`；向量缺失、指纹或维度失配时不报错，自动降级保留词法结果。**关闭 SQLite 读事务后**经 `asyncio.to_thread` 卸载 `numpy` 精确矩阵点积 `matrix @ query_vec`；检出损坏非有限向量或点积立即 Fail-Closed 抛 `StorageError(retryable=False)`，合法结果裁剪至 `[-1.0, 1.0]`。④ 严格以 `request.now` 计算衰减：`none` 为 `1.0`，`episodic` 按 `age_days = max(0.0, (now_us - COALESCE(last_accessed_at_us, created_at_us)) / 86_400_000_000.0)` 结合 `strength` 软降权；融合生成有限 `score` 与无正文数值 `score_breakdown`。⑤ 按规范 `ref` 合并词法与向量候选、水合去重排序的 `origin_sender_ids`，对原文命中按换行折叠/规范化 `\n` + 剔 `Cc`/`Cf` 规则清洗并按 UTF-8 字符边界截断为合法 `title`（`<= 256` 字节）与 `summary`（`<= 4096` 字节），清洗后为空则跳过该异常候选；去重后候选总数记为 `total_candidates`。 |
| **② 全局确定性排序** | 对全部 `total_candidates` 条候选按分值降序、同分按 `ref` 原始 UTF-8 字节序升序排序，即 `(-score, ref.encode("utf-8"))`。 |
| **③ 截断前顺序 `max_per_sender`** | 顺序扫描第 ② 阶段列表：当 `max_per_sender` 非空且命中满足 `trust_tier == TrustTier.member` 时，若其 `origin_sender_ids` 中任一说话人计数已达上限，则跳过并累加 `capped_hits += 1`，不占 `limit` 且由后排递补；否则采纳并对其中全部说话人计数 `+1`。`scope_admin` 与 `system` 命中豁免封顶且不占 `member` 槽位。 |
| **④ 提前截断与无正文遥测** | 采纳数达 `request.limit` 立即终止扫描，恒满足 `total_candidates >= len(hits) + capped_hits`；随后填充无正文非负有限 `latencies_ms` 并返回 `SearchResponse`。 |

#### 可选 `sqlite-vec` 内部索引替换边界

- **默认零扩展与无应用层向量缓存：** 默认仅依赖 `aiosqlite`、`numpy` 与 `pydantic`，零原生 C 扩展，且不维护脱离 SQLite WAL 的应用层内存向量缓存，天然满足跨进程 WAL 快照强一致与零清除复活。
- **内部策略边界（`locimem[vec]`）：** 当超大单 Scope 语料（数万条以上）将内部 `VectorSearchStrategy` 切换为 `sqlite-vec` 时，可通过 `vec0` C 层 SIMD 扫描省去 SQLite 到 Python 的 `BLOB` 拷贝，且必须遵守四条红线：
  1. `vec0` 由同一 `SQLiteMemoryStore` 在同一 `BEGIN IMMEDIATE` 写事务内维护，绝不绕过 `MemoryStore` 事务：在 `commit_artifacts` 写入、`purge_scopes` 删除、`retire_artifact` / `restore_artifact` 原样保留。
  2. `artifact_embeddings` 保持唯一跨语言 ABI 事实源，`vec0` 仅为按 `(embedding_fingerprint, vector_dim)` 可随时重建的加速投影；未装 `sqlite-vec` 时无损退回 `numpy` 精确检索。
  3. `vec0` 召回候选必须回表复验 `ScopeFilter`、活跃有效态、`families`、`embedding_fingerprint` 与 `vector_dim`。
  4. 仅替换第 ① 阶段向量打分，第 ②–④ 阶段保持完全一致。

### 5. 验收原则

本后端所有行为不变量均通过公开 `MemoryStore`、`SearchIndex` 与 `IMScopePolicy` 接口在真实临时文件 SQLite 数据库上进行黑盒回归验证，禁用内存伪造替代 WAL 与文件锁，并覆盖原生 `sqlite3` `STRICT` 约束、迁移校验和门禁、并发冲突、物理清除守卫、零 `ANALYZE` 下的 `EXPLAIN QUERY PLAN` 索引命中以及 `latencies_ms`/`score_breakdown` 零正文检查。

## 缺点与代价

- **预分词索引空间开销：** `sources_fts` 与 `artifacts_fts` 存储空格分隔的预分词文本并配两张 4 列删除映射表，相较仅存原文本增加约 1.5x–2.5x 的文本索引占用，依赖 `prune_unreferenced_sources` 定期回收无引用终态原文缓解。
- **单写队列串行化限制：** 进程内所有写操作经单写队列串行执行，但 SQLite WAL 内核本身即单写者，串行化反倒消除了锁竞争重试抖动，并足以覆盖常规 IM 群聊与私聊吞吐。
- **无词典查询 bigram 的局部召回权衡：** 多字 CJK 查询仅发 bigram 虽显著压制虚字噪声，但在少数错别字跨字匹配下召回略低于全字匹配，需由向量通道互补并在 `eval/` 中文基准上验证。
- **大单 Scope 精确余弦的线性扫描边界：** 默认无应用层缓存的 `numpy` 精确余弦对单个活跃 Scope 呈线性复杂度；超过数万条单 Scope 活跃向量后需启用可选 `sqlite-vec` 或引入离线巩固裁剪。

## 理由与备选方案

- **应用层进程内内存向量缓存（含 Seqlock / `PRAGMA data_version` 失效协议）——否决：** 1536 维 `float32` 实测显示，单 Scope 100–5,000 条活跃记忆直接从 SQLite Page Cache 读取并经 `numpy` 计算仅需 0.11–18 ms，远低于 Embedding/LLM 网络耗时；在 SQLite WAL 之外维护第二份矩阵缓存不仅吃内存，还因 `PRAGMA data_version` 按连接局部计数且受本进程写影响、前缀 Scope 无法在建立快照前预采样而极易引入并发清除复活漏洞。直接复用 SQLite WAL 快照最简单也最安全。
- **27 字符定宽 ISO 8601 `TEXT` 时间戳——否决：** 虽便于裸 `sqlite3` CLI 直读，但 B-tree 索引每条占 27 字节（对比整数 8 字节），且存在小数位宽与时区写法漂移风险，计算 `episodic` 衰减时长亦须二次解析；带符号 64 位整数微秒 `*_us` 在索引紧凑度、精确瞬时比较与跨语言一致性上全面占优。
- **外部内容 FTS5（`content=`）或无映射表线性删除——否决：** 外部内容 FTS5 删除时须传入与原索引逐字节一致的旧分词文本，跨语言实现极易破坏倒排表；无映射表执行 `DELETE FROM sources_fts WHERE source_id = ?` 会触发全表扫描阻塞单写队列。标准 FTS5 加 4 列 `*_fts_map` 兼顾标准 SQL 安全性、O(log N) 删索引与主表零 FTS5 耦合。
- **SQLite `unicode61` / `trigram` 或第三方 `jieba` 分词——否决：** `unicode61` 无法切分连续中文且随 SQLite 内嵌 Unicode 版本漂移；`trigram` 漏检高频 1–2 字中文词且索引膨胀；`jieba` 破坏零依赖与跨语言一致性。预分词 unigram/bigram 配合 `tokenize = 'ascii'` 零依赖且逐词确定。
- **独立向量数据库（Qdrant / Milvus / Chroma）——否决：** 引入外部进程运维成本与双写最终一致窗口，破坏 `purge_scopes` 原子清除隔离；单文件 SQLite 配合可选内部 `sqlite-vec` 同时保留 ACID 隔离与大语料扩展能力。

## 先例与参考

- **SQLite WAL、事务隔离与 `BEGIN IMMEDIATE`：** [SQLite Write-Ahead Logging](https://www.sqlite.org/wal.html)、[SQLite Transactions](https://www.sqlite.org/lang_transaction.html)
- **SQLite `STRICT` 表与外键约束：** [SQLite STRICT Tables](https://www.sqlite.org/stricttables.html)、[SQLite Foreign Key Support](https://www.sqlite.org/foreignkeys.html)
- **SQLite FTS5 虚表与 `bm25()`：** [SQLite FTS5 Extension](https://www.sqlite.org/fts5.html)
- **可选 SQLite 向量加速扩展：** [sqlite-vec](https://github.com/asg017/sqlite-vec)

## 未决问题

- **排序与衰减超参数标定：** 第 4 节阶段 ① 的词法/向量融合权重、`artifacts_fts` 列权重（`w_title`、`w_summary`）与 BM25 归一化尺度、`episodic` 衰减半衰期、原文兜底权重及向量余弦过线阈值均为未标定初始占位参数，须在 `eval/` 中对照当前基线与原文检索基线完成同口径 A/B 实证标定。

## 未来扩展

- 在 `eval/` 消融验证后，通过增量前向迁移（`schema_migrations.version >= 2`）在同一存储后端内增加可选 `GraphStore` 关系表、离线巩固表与结构化可观测性表。
- 当超大单群语料触发精确余弦延迟预算时，以零上层代码改动开启 `locimem[vec]`（`sqlite-vec`）或真正的 ANN 内部加速策略，并在 `eval/` 中验证召回率与 P95 延迟收益。
