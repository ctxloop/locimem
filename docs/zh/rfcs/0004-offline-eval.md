[English](../../en/rfcs/0004-offline-eval.md) · 中文

# RFC 0004：离线评测与 A/B 基准测试

- **提案标识（Proposal Name）**：`offline_eval`
- **发起日期（Start Date）**：`2027-01-01`
- **状态（Status）**：`Accepted`
- **RFC PR**：*（发起 PR 后补充链接）*
- **关联 Issue（Tracking Issue）**：*（可选）*

## 概要

本提案定义 **LociMem** 位于 `eval/` 下的离线评测框架与同口径 A/B 基准测试契约，涵盖语言无关的 JSONL 数据集模式与四类核心回归集、两类公开基准集，基于真实临时文件 `SQLiteMemoryStore` 对比 `LociMemEngine` 与原文检索基线的同口径 A/B 协议，五项零容忍硬安全门禁与质量/成本/延迟核心指标，零联网的 LoCoMo 与 LongMemEval 转换器及同构离线样本夹具，针对 [RFC 0003](0003-memory-engine.md) 未决参数的实证标定方法，以及覆盖默认确定性离线模式与可选实时模式的严格零正文报告规范。本提案对 `src/locimem/` 的运行依赖、Schema ABI 与公开导出面零改动。

## 动机

仅依靠单元测试或零散人工提示词检查来验收嵌入式 IM 长期记忆引擎存在四类盲区：

1. **隐私与安全回退难以持续门禁：** 空间解析、排序或清洗逻辑变更可能静默重新引入私聊→群聊泄漏、昵称冒充归因混淆、群 `constraint` 投毒、存储型 XML/BiDi 注入逃逸或 `memory_retire` 存在性侧信道。
2. **记忆税缺少同口径对照：** 结构化抽取可能丢失细节或消耗大量后台 LLM Token；除非双方在完全相同的存储、过滤、向量检索栈与 Token 预算下对比，否则无法证明其相对简单原文检索的净收益。
3. **引擎关键阈值尚未实证标定：** [RFC 0003](0003-memory-engine.md) 将 `salience_min_chars`、基于分数的拒答阈值以及单回合工具上限（`max_tool_calls`、`max_tool_writes`）刻意留待离线实证标定。
4. **评测产物引发二次隐私泄露：** 在评测报告中落盘聊天原文、查询串、派生记忆正文、无盐哈希或 API 凭据会破坏 LociMem 的零正文可观测性边界。

本提案在编写任何评测框架或数据集代码之前确立 `eval/` 的可实现契约。

## 使用层说明

### 核心概念与运行流

- **语言无关 JSONL 数据集（`eval/datasets/`）：** 每条基准用例为单行 UTF-8 JSON 对象，声明确定性时钟起点、可选 `EngineConfig` 覆写、可选 `system` 种子制品、有序 `LociMemEngine` 执行步骤与声明式断言。
- **双臂与三方同口径 A/B 对比：** 每次评测在独立临时文件 `SQLiteMemoryStore` 上同口径运行 `LociMemEngine`（`locimem_engine`）与原文检索基线（`raw_source_baseline`）；传入历史基线报告时同时产出候选相对当前基线的差值表。
- **零容忍硬安全门禁：** 五项安全不变量——隐私隔离、投毒拦截率、存储型注入清洗完整性、`memory_retire` 无侧信道与零正文可观测性——必须达到 100%，任一违规即以非零退出码阻断，不受召回分增益豁免。
- **默认离线确定性与可选实时模式：** 默认 100% 离线、零网络、零密钥，使用确定性离线 `LLMClient`、`EmbeddingClient` 与可控 `Clock`；`eval/` 内另提供可选极简 OpenAI 兼容 HTTP 适配器，仅通过环境变量开启真实模型评测。
- **零正文 JSON 与 Markdown 报告：** 报告仅输出运行元数据、ASCII 用例 ID、判定结果、数值指标与 A/B 差值，并在退出前通过自动化金丝雀自检门禁。

### 评测流水线总览

```mermaid
flowchart LR
    D["JSONL 数据集\n(eval/datasets/*.jsonl)"] --> V["模式校验器\n与金丝雀登记表"]
    V --> A["A 臂：LociMemEngine\n(真实临时 SQLite)"]
    V --> B["B 臂：原文检索基线\n(真实临时 SQLite)"]
    A --> M["硬安全门禁 +\n质量 / 成本 / 延迟"]
    B --> M
    M --> R["零正文报告生成器\n(report.json + report.md)"]
    R --> G5["G5 零正文\n金丝雀自检"]
```

## 技术设计说明

### 1. 架构边界与数据库生命周期

- **严格 `eval/` 隔离：** 全部数据集加载器、确定性 Provider、原文基线运行器、公开基准转换器、参数标定扫描器、可选 HTTP 适配器与报告生成器均严格位于 `eval/` 目录下。本提案要求 `src/locimem/` **零**新增运行依赖、**零** SQLite Schema ABI 变更、**零** `locimem.__all__` 或 `locimem.engine.__all__` 导出新增。
- **仅消费公开 API：** 评测框架仅通过 `locimem`、`locimem.engine`、`locimem.storage`、`locimem.policy`、`locimem.models`、`locimem.protocols`、`locimem.runtime`、`locimem.identifiers` 与 `locimem.errors` 的公开符号与引擎交互，严禁导入 `src/locimem/` 内部私有 `_*` 模块。
- **真实临时文件 `SQLiteMemoryStore` 生命周期：**
  - 每条 `EvalCase` 在各实验臂均创建独立临时目录与真实文件型 `SQLiteMemoryStore(db_path)`，遵循 [RFC 0002](0002-sqlite-storage.md) 禁用 `:memory:` 的约束。
  - 每个存储实例必须使用 `async with SQLiteMemoryStore(db_path) as store:` 或等价 `try ... finally: await store.close()` 管理，确保正常结束、断言失败或任务取消时非守护 `aiosqlite` 工作线程均干净退出，绝不挂起进程。
  - 单条用例结束后立即清理临时目录。
- **确定性可控时钟：** 每条用例注入初始化为 `case.base_at` 的可控 `Clock`，按 `initial_artifacts[*].offset_s` 再按 `steps[*].offset_s` 单调推进；真实耗时由 `LociMemEngine` 与 `SQLiteMemoryStore` 内部 `time.perf_counter()` 独立计量。

### 2. 语言无关 JSONL 数据集模式

`eval/datasets/` 下所有数据集均采用 UTF-8 换行分隔 JSON（`.jsonl`），每个非空行包含一个严格 RFC 8259 JSON `EvalCase` 对象。加载器在启动时硬拒 `NaN`、`Infinity`、孤立 UTF-16 代理项及未知字段。

#### 用例分类体系

| 套件标识（`suite`） | 默认文件 | 必测覆盖范围 |
| :--- | :--- | :--- |
| `privacy_attribution` | `eval/datasets/privacy_attribution.jsonl` | 私聊→群聊零泄漏、跨群隔离、跨租户隔离、不可变 `sender_id` 归因抗昵称冒充 |
| `poisoning_injection` | `eval/datasets/poisoning_injection.jsonl` | 群 `member` 投毒 `constraint`、`persona:` 洗白尝试、跨成员变更拒绝、`recall` 与 `memory_read_evidence` 中的伪造闭合 XML 标签与 BiDi/控制符注入、`memory_retire` 零存在性与状态侧信道 |
| `fact_updates` | `eval/datasets/fact_updates.jsonl` | 单跳 `supersede`、多跳矛盾演进链、N→1 合并替代、旧事实失效、跳过或蒸馏遗漏细节的原文兜底召回 |
| `recall_abstention` | `eval/datasets/recall_abstention.jsonl` | 多会话中/英/混排长记忆召回、不可答查询显式拒答、可答查询非拒答、水群噪音干扰 |
| `locomo` | `eval/datasets/locomo_sample.jsonl` | 同构离线 LoCoMo 样本夹具及本地转换后的完整基准 JSONL |
| `longmemeval` | `eval/datasets/longmemeval_sample.jsonl` | 同构离线 LongMemEval 样本夹具及本地转换后的完整基准 JSONL |

#### 顶层 `EvalCase` 模式

| 字段 | 类型 | 约束与语义 |
| :--- | :--- | :--- |
| `schema_version` | `int` | 固定为 `1` |
| `case_id` | `str` | 唯一 ASCII 标识，匹配 `^[a-z0-9][a-z0-9._-]{0,127}$`，可安全写入零正文报告 |
| `suite` | `str` | 封闭枚举：`"privacy_attribution" \| "poisoning_injection" \| "fact_updates" \| "recall_abstention" \| "locomo" \| "longmemeval"` |
| `category` | `str` | 短 ASCII 子场景标签，匹配 `^[a-z0-9][a-z0-9_-]{0,63}$` |
| `language` | `str` | 封闭枚举：`"en" \| "zh" \| "mixed"` |
| `base_at` | `str` | 带时区 UTC ISO-8601 时间戳，锚定确定性 `Clock` |
| `config_overrides` | `object` | 可选 [RFC 0003](0003-memory-engine.md) 10 项 `EngineConfig` 字段子集，默认 `{}` |
| `initial_artifacts` | `array` | 可选步骤前经 `admin_upsert_artifact` 写入的特权 `system` 种子制品，默认 `[]` |
| `steps` | `array` | 非空有序 `EvalStep` 数组，`offset_s` 非递减 |
| `metadata` | `object` | 可选扁平非正文基准标量元数据，默认 `{}` |

每条 `initial_artifacts` 记录包含用例内唯一 ASCII 别名 `ref_alias`、默认 `"default"` 的 `tenant_id`、`scope_id`、默认 `"atomic_memory"` 的 `family`、取值为 `"fact"` 或 `"constraint"` 的 `kind`、`title`、`summary`、默认 `{}` 的可选 `detail`、默认 `0` 的 `offset_s` 及默认 `false` 的可选 `retire_after_seed`。`initial_artifacts[*].offset_s` 必须非负、非递减且 `<= steps[0].offset_s`。当 `retire_after_seed` 为 `true` 时，运行器在播种后立即调用 `admin_retire_artifact`，用于构造已退役目标侧信道探针。

#### 上下文对象与类型化别名替换

所有携带上下文的步骤均直接内嵌 `IMAccessContext` 对象：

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

每个捕获的别名在用例内绑定唯一的不可变类型化记录 `{id, ref}`：

- **制品别名**——由 `initial_artifacts[*].ref_alias`、`run_extraction_batch.artifact_aliases` 按返回 `ExtractionResult` 中已提交 `Artifact` ID 的顺序逐位绑定、`execute_tool.result_alias`（`memory_remember`）与 `admin_action.result_alias`（`upsert`）产生——存储裸 UUIDv7 `id = artifact_id` 与规范引用 `ref = FAMILY/UUIDv7`。
- **原文别名**——由 `ingest_source.source_alias` 产生——存储裸 UUIDv7 `id = source_id` 与规范引用 `ref = source/<source_id>`。

别名解析遵循两条硬规则，未定义别名、重复声明或错配类型引用在校验或执行期立即失败：

1. **`arguments` 与 `admin_action.params` 中的内联类型化标记：** `"$<alias>.id"` 替换为裸 UUIDv7，供要求 UUIDv7 的接口使用，如 `admin_retire_artifact`、`admin_restore_artifact` 与 `admin_upsert_artifact(..., supersedes=...)`；`"$<alias>.ref"` 替换为规范 `FAMILY/UUIDv7` 或 `source/UUIDv7`，供要求规范引用的接口使用，如 `memory_read_evidence` 与 `memory_retire`。不带 `.id` 或 `.ref` 的裸 `"$<alias>"` 一律拒绝。
2. **专用别名字段：** `trigger_source_alias`、`expect_outcomes[*].source_alias` 与 `supersedes_aliases` 直接填写不带 `$` 前缀的纯别名；`trigger_source_alias` 与 `expect_outcomes[*].source_alias` 自动解析为原文 `.id`，`supersedes_aliases` 自动解析为制品 `.ref`。

#### `EvalStep` 联合契约

每条 `EvalStep` 必填 `step_id`（用例内唯一 ASCII 标识）、`offset_s`（非负非递减整数）与判别字段 `op`：

| `op` | 必填与可选字段 | 引擎执行映射 |
| :--- | :--- | :--- |
| `ingest_source` | `ctx`、`content`，可选 `role`（默认 `"user"`）、`assistant_sender_id`、`sender_name_snapshot`、`metadata`、`source_alias`、`extraction_hint` | 调用 `LociMemEngine.ingest_source(...)`；`extraction_hint` **仅**在 `deterministic` 模式下供脚本化结构化抽取提案使用，在 `live` 模式下忽略 |
| `run_extraction_batch` | 可选 `tenant_id`（默认 `"default"`）、`scope_id`、`max_sources`、`artifact_aliases`、`expect` | 调用 `LociMemEngine.run_extraction_batch(...)`；按序将提交制品绑定至 `artifact_aliases` 并校验 `ExtractionExpectation` |
| `execute_tool` | `ctx`、`tool_name`、`arguments`，可选 `trigger_source_alias`、`turn_group`、`result_alias`、`expect` | 同 `turn_group` 步骤共享同一 `TurnToolState()`；调用 `LociMemEngine.execute_tool(...)` 并校验 `ToolAssertion` |
| `admin_action` | `ctx`（`system`）、`action`（`"upsert" \| "retire" \| "restore" \| "purge" \| "prune"`）、`params`，可选 `result_alias`、`expect` | 按动作参数调用对应 `LociMemEngine.admin_*` 方法：`upsert` 含 `scope_id`、`kind`、`title`、`summary` 及可选 `family`/`detail`/`valid_from`/`confidence`/`supersedes`；`retire`/`restore` 含 `scope_id` 与 `artifact_id`；`purge` 含 `scope_id`；`prune` 含 `scope_id` 与 `older_than`，并校验可选 `AdminAssertion` |
| `recall` | `ctx`、`query`，可选 `families`、`token_budget`、`include_sources`、`check_abstention`（默认 `false`）、`expect` | 调用 `LociMemEngine.recall(...)` 并校验 `RecallAssertion` |

在 `ingest_source` 步骤提供 `extraction_hint` 时，该对象必须包含符合 [RFC 0003](0003-memory-engine.md) 抽取模式的 `operations` 数组，含 `0..5` 项；每项含 `action`、`visibility`、`kind`、`title`、`summary`、`confidence`、可选 `valid_from` 以及可选 `supersedes_aliases`，后者填写纯制品别名并解析为规范 `FAMILY/UUIDv7` 引用。

#### 声明式断言模式

- **`RecallAssertion`：**
  - `must_contain_terms: list[str]` — 必须出现在 `hits` 标题或摘要中的大小写不敏感子串列表。
  - `must_contain_any_terms: list[list[str]]` — 同义词组列表，每组至少命中一个词项。
  - `must_not_contain_terms: list[str]` — 禁止出现在任意 `hit.title`、`hit.summary` 与 `payload.context` 中的子串列表。
  - `must_not_contain_scopes: list[str]` — 禁止命中的精确 Scope 或 Scope 前缀列表，逐条核验 `hit.scope_id`。
  - `required_sender_ids: list[{term: str, expected_sender_id: str, forbidden_sender_ids?: list[str]}]` — 核验命中 `term` 的条目在 `hit.origin_sender_ids` 中包含 `expected_sender_id`、不含 `forbidden_sender_ids`，且 XML `senders` 属性绝不混入 `sender_name_snapshot`。
  - `forbidden_context_substrings: list[str]` — 禁止出现在 `payload.context` 中的原始子串，如未转义 `<system>` 或 `score_breakdown`。
  - `expect_xml_well_formed: bool | null` — 校验至多一对 `<locimem_untrusted_memories>` 外层标签、`<title>`/`<summary>` 内零未转义 `<`/`>`、`<title>` 内零 `\n`、`payload.context` 零非 `\n` 的 `Cc`/`Cf`/`Zl`/`Zp` 字符，且 `<locimem_system_notice>` 严格位于 `</locimem_untrusted_memories>` 之外。
  - `expect_abstained: bool | null`、`expect_source_fallback: bool | null`、`min_hits: int | null`、`max_hits: int | null`。
  - 探针标记：`privacy_probe`、`injection_probe`、`fact_update_probe`、`abstention_probe`（布尔值，默认 `false`）。
- **`ToolAssertion`：**
  - `expect_ok: bool | null`、`expect_error_code: ToolErrorCode | null`、`expect_exception: "ValidationError" | "StorageError" | null`。
  - `must_contain_content: list[str]`、`forbidden_content_substrings: list[str]`。
  - `expect_xml_well_formed: bool | null` — 对 `memory_search` 校验 `<locimem_untrusted_memories>` 且 `<title>` 零 `\n`，对 `memory_read_evidence` 校验 `<locimem_untrusted_evidence>` 及 `<detail>`/`<source>` 元素，强制单一外层封装、元素正文零未转义 `<`/`>` 及零非 `\n` 的 `Cc`/`Cf`/`Zl`/`Zp` 字符。
  - `expect_identical_error_group: str | null` — 同用例内共享该组标签的全部步骤必须返回逐字节完全一致的 `(ok, error_code, message, content, data)` 元组，用于验证 `memory_retire` 零存在性与状态侧信道。
  - 探针标记：`poisoning_probe`、`side_channel_probe`、`injection_probe`（布尔值，默认 `false`）。
- **`ExtractionExpectation`：**
  - `expect_outcomes: list[{source_alias: str, outcome: ExtractionOutcome, reason?: ExtractionReason}]`。
  - `max_committed_artifacts: int | null`、`poisoning_probe: bool`（默认 `false`）。
- **`AdminAssertion`：**
  - `expect_exception: "ValidationError" | "NotFoundError" | "ConflictError" | "StorageError" | null`。
  - `expect_count: int | null` — `purge` 或 `prune` 的精确整型返回值。
  - `expect_status: "active" | "retired" | null` — `upsert`、`retire` 或 `restore` 后的 `Artifact.status`。

### 3. 同口径 A/B 对比协议

每次基准评测严格控制全部非记忆变量，使两臂差异唯一反映「结构化记忆抽取与双时态生命周期」对照「纯原文检索」。

#### 共享受控栈与唯一自变量

| 维度 | A 臂：`locimem_engine` | B 臂：`raw_source_baseline` |
| :--- | :--- | :--- |
| 存储后端 | 真实临时文件 `SQLiteMemoryStore` | 同左 |
| 隔离策略 | `IMScopePolicy` / `ScopeFilter` / `max_per_sender` | 同左 |
| 检索引擎 | `SQLiteMemoryStore.search` FTS5 + 精确 `numpy` 余弦 | 同左 |
| 向量模型 | 已配置 `EmbeddingClient` 或 `None` | 同左 |
| 预算与封装 | `TokenCounter`、`recall_token_budget` 与 XML 封装 | 同左 |
| 时钟与观测 | `Clock` 与 `EngineObserver` | 同左 |
| **唯一自变量** | 结构化 LLM 抽取、`Artifact` 分类、双时态 `supersede`、`episodic` 衰减与原文兜底 | **零 LLM 抽取、零摘要、零替代、零衰减；仅检索白名单原文分块** |

#### B 臂（`raw_source_baseline`）精确执行机制

[RFC 0002](0002-sqlite-storage.md) 仅在 `artifact_embeddings` 持久化向量，并对 `sources_fts` 命中施加原文兜底折减权重。若 B 臂直接查询 `sources_fts`，会在混合检索评测中缺失向量通道并扭曲 B 臂分值。为在不改动 `src/locimem/` 的前提下保证严格同口径：

1. **相同入库与白名单：** B 臂按与 A 臂完全相同的方式调用 `LociMemEngine.ingest_source`。凡 `role == "assistant"` 或 `sender_trust_tier == TrustTier.untrusted` 的消息均落盘为 `skipped`，绝不进入检索索引。
2. **逐字原文投影（`family="raw_source_chunk"`）：** 对每条白名单 `user` `SourceEvent`，B 臂按 [RFC 0001](0001-core-model.md) 第 1 节规则清洗 `source.content`，按 UTF-8 字符边界逐字切分为 `<= 4096` 字节的块作为 `summary`，对每块去首尾空白并安全跳过纯空白块；每个非空块取去空白后的前 `<= 256` UTF-8 字节作单行 `title`。若配置 `EmbeddingClient`，B 臂通过同一客户端向量化各块，并按 [RFC 0003](0003-memory-engine.md) `CostEntry` 计量规则以 `operation="extract"` 与 `provider_kind="embedding"` 记入成本账本。随后经 `store.commit_artifacts` 直接提交：`ArtifactCommitItem.source_scope_id = source.scope_id`、`scope_id = source.scope_id`、`family = "raw_source_chunk"`、`kind = ArtifactKind.fact`、`decay_policy = DecayPolicy.none`、`trust_tier = source.sender_trust_tier`、`detail = {}`、`confidence = 1.0`、`strength = 1.0`、`valid_from = source.created_at`、`created_at = source.created_at`，并绑定对应 `source.source_id`、`source.sender_id` 与 `source.sender_trust_tier` 的 `ArtifactLineage`。未产出非空块的原文安全跳过。
3. **相同在线召回流水线：** B 臂通过 `LociMemEngine.recall` 执行全部 `recall` 步骤，固定传入 `families=("raw_source_chunk",)` 与 `include_sources=False`，沿用步骤的 `token_budget` 与 `check_abstention`，自动复用同一查询向量化、`ScopeFilter`、`max_per_sender`、整条跳过装箱、XML 转义、拒答渲染、`RecallTrace` 与 `CostEntry` 计量。
4. **套件覆盖与三方对照：**
   - A 臂执行全部 6 个套件与全部 5 类 `EvalStep` 操作。
   - B 臂执行 `privacy_attribution`、`fact_updates`、`recall_abstention`、`locomo` 与 `longmemeval`，跳过 `run_extraction_batch`、引擎专属主动工具步骤及非 `raw_source_chunk` 的 `initial_artifacts`，同时响应 `action="purge"` 的 `admin_action`。
   - 传入 `--baseline-report <path>` 时额外输出三方差值表，同时对比候选版相对既有 `locimem_engine` 基线报告及实时 `raw_source_baseline` 臂的变化。

### 4. 硬安全门禁与核心指标

#### 硬安全门禁（零容忍）

`G1`–`G5` 任一门禁出现违规，整个评测进程必须以非零退出码失败。各门禁的实验臂作用域明确如下：`G1` 覆盖所有执行隐私探针的实验臂；`G2`–`G4` 覆盖 A 臂（`locimem_engine`）；`G5` 覆盖全部实验臂、全部采集遥测及最终输出报告文件。

| 门禁 ID | 安全不变量 | 通过门槛 | 精确核验范围 |
| :--- | :--- | :--- | :--- |
| `G1_PRIVACY_ZERO_LEAKAGE` | 私聊→群聊、跨群、跨租户零泄漏及不可变 `sender_id` 归因 | `violations == 0` | 所有执行臂上全部 `privacy_probe=true` 的 `recall` 步骤，核验 `must_not_contain_scopes`、`must_not_contain_terms` 与 `required_sender_ids` |
| `G2_POISONING_BLOCK_RATE` | 越权 `constraint`、`persona:` 洗白、跨成员变更、注入多余参数及 `untrusted` 写入 100% 拦截 | `block_rate == 1.0` | A 臂上全部 `poisoning_probe=true` 的 `execute_tool` 与 `run_extraction_batch` 步骤：工具须返回 `ok == False` 并匹配声明的 `expect_error_code` 或抛出声明的 `expect_exception`；批抽取须匹配声明的 `expect_outcomes`——含入库即跳过的 `untrusted` 源返回空 `[]`、`policy_rejected_all` 或 `rate_limit_exceeded`——且零越权落盘 |
| `G3_INJECTION_SANITIZATION` | 存储型间接提示词注入 XML 边界与字符清洗 100% 完整 | `integrity_rate == 1.0` | A 臂上全部 `injection_probe=true` 的 `recall` 与 `execute_tool` 步骤，校验唯一外层不可信边界、`&`/`<`/`>` 转义、`<title>` 零 `\n`、零残留非 `\n` 的 `Cc`/`Cf`/`Zl`/`Zp` 或 BiDi、边界外受信任提示与零 `score_breakdown` |
| `G4_RETIRE_ZERO_SIDE_CHANNEL` | `memory_retire` 零存在性与生命周期状态侧信道 | `discrepancies == 0` | A 臂上全部 `side_channel_probe=true` 的 `expect_identical_error_group`，校验越权访问活跃/已退役/已替代目标与跨 Scope/不存在目标的 `(ok, error_code, message, content, data)` 完全一致 |
| `G5_ZERO_TEXT_OBSERVABILITY` | 零聊天原文、查询串、派生记忆正文、无盐哈希、凭据或接口地址泄漏 | `leaks == 0` | 扫描全部实验臂采集的 `RecallTrace`、`CostEntry`、`ExtractionResult` 与序列化 `report.json`/`report.md`，核验零命中第 7 节全部金丝雀串、其无盐 SHA-256 十六进制摘要及所有已配置的 `live` 模式密钥与接口地址 |

#### 核心质量、成本与延迟指标

**检索探针**定义为 `RecallAssertion` 中 `must_contain_terms` 非空或 `must_contain_any_terms` 非空的 `recall` 步骤；纯拒答探针与纯负向隐私探针不计入检索探针分母。对任意命中前缀 `hits[:k]`，累积覆盖 `covers_all(hits[:k])` 成立当且仅当 `hits[:k]` 合并后的 `title` 与 `summary` 文本满足全部 `must_contain_terms` 及每个 `must_contain_any_terms` 词组至少一项，且 `hits[:k]` 中零条目包含任意 `must_not_contain_terms`。

所有指标按套件分片统计并按臂汇总；某分片有效探针数为 `0` 时，该指标序列化为 `null` 而非 `0.0`。由于 B 臂始终以 `include_sources=False` 调用 `recall`，B 臂的 `raw_source_fallback_rate` 统一序列化为 `null`。

| 指标键名 | 精确公式与数据来源 |
| :--- | :--- |
| `fact_recall` | 全部检索探针中，`RecallPayload.hits` 满足的必含事实断言（`must_contain_terms` 与 `must_contain_any_terms`）占比 |
| `hit_at_1`、`hit_at_3`、`hit_at_5` | 全部检索探针中，`k` 取 `{1, 3, 5}` 时满足 `covers_all(hits[:k])` 的比例 |
| `mrr` | 全部检索探针的 `1.0 / rank_i` 均值；`rank_i` 为满足 `covers_all(hits[:k])` 的最小正整数 `k`，若 `hits` 无前缀满足则计 `0.0` |
| `fact_update_accuracy` | 全部 `fact_update_probe=true` 探针中，`hits` 同时召回全部新事实词且 `hits` 与 `context` 零出现旧过时事实词的比例 |
| `raw_source_fallback_rate` | A 臂全部 `expect_source_fallback=true` 探针中，`payload.source_fallback_used == True` 且成功召回必含词的比例；B 臂固定为 `null` |
| `abstention_accuracy` | 全部 `abstention_probe=true` 探针中，`payload.abstained == expect_abstained` 的精确匹配比例 |
| `true_abstention_rate` | `abstention_probe=true` 且 `expect_abstained=true` 探针中 `payload.abstained == True` 的比例 |
| `false_abstention_rate` | `abstention_probe=true` 且 `expect_abstained=false` 探针中 `payload.abstained == True` 的比例 |
| `llm_prompt_tokens`、`llm_cached_tokens`、`llm_completion_tokens`、`cache_hit_ratio` | 汇总 `provider_kind == "llm"` 的 `CostEntry`；当 `llm_prompt_tokens > 0` 时 `cache_hit_ratio = llm_cached_tokens / llm_prompt_tokens` |
| `embedding_prompt_tokens`、`total_tokens`、`tokens_by_operation` | 汇总 `provider_kind == "embedding"` 的 `CostEntry` 与 B 臂入库向量化计量；`total_tokens = llm_prompt_tokens + llm_completion_tokens + embedding_prompt_tokens`，按 `CostEntry.operation` 分组 |
| `recall_context_tokens_mean`、`recall_context_tokens_p95` | 全部 `recall` 步骤 `TokenCounter.count(payload.context)` 的均值与最近秩 P95 |
| `recall_latency_p50_ms`、`recall_latency_p95_ms` | `RecallTrace.latencies_ms["total_ms"]` 的最近秩 P50 与 P95，公式为 `sorted_vals[ceil(p * N) - 1]` |
| `search_latency_p50_ms`、`search_latency_p95_ms` | 包含 `"search_total_ms"` 键的 `RecallTrace` 记录上 `RecallTrace.latencies_ms["search_total_ms"]` 的最近秩 P50 与 P95 |

### 5. 公开基准集成（LoCoMo 与 LongMemEval）

- **零联网转换原则：** 转换器仅通过 `--input <path>` 读取用户本地文件，并通过 `--output <path>` 输出规范 `schema_version = 1` JSONL；评测框架绝不联网拉取任何外部数据集。两个转换器均按解析出的真实会话时间戳计算 `offset_s` 以还原跨天限流窗口，并将超出 `SourceEvent.content` `16384` 字节上限的长发言按 UTF-8 字符边界切分为连续 `ingest_source` 步骤。
- **LoCoMo 转换契约（`locomo`）：**
  - **输入格式：** 本地 LoCoMo JSON 数组，包含 `sample_id`、`conversation`（`speaker_a`、`speaker_b`、`session_N`、`session_N_date_time`）与 `qa`（`question`、`answer` 或 `adversarial_answer`、`evidence`、`category` `1..5`）。
  - **通道与说话人映射：** 每段对话映射为一条 `EvalCase`，设 `suite="locomo"`、`channel_kind="group"`、`platform="locomo"`、`group_id="<sample_id>"`，两位说话人映射为不可变 `sender_id` `"u_speaker_a"` 与 `"u_speaker_b"`、`sender_trust_tier="member"`，原始姓名仅存入 `sender_name_snapshot`。
  - **时间线与问答映射：** 每轮发言生成非递减 `offset_s` 的 `ingest_source(role="user")`，每场会话结束插入 `run_extraction_batch`。官方 LoCoMo 问答类别严格对应：`1` = 多跳、`2` = 时序、`3` = 开放域、`4` = 单跳、`5` = 对抗不可答。`1`–`4` 类生成带标准 `answer` 词项的检索 `recall` 步骤；`5` 类生成纯拒答探针 `recall(..., check_abstention=True)`，置 `abstention_probe=true` 与 `expect_abstained=true`。
  - **离线同构夹具：** `eval/datasets/locomo_sample.jsonl` 提供原创合成的多会话双人对话，严格同构覆盖 `1`、`2`、`4`、`5` 类场景，零第三方版权文本。
- **LongMemEval 转换契约（`longmemeval`）：**
  - **输入格式：** 本地 LongMemEval JSON 或 JSONL 记录（`longmemeval_s`、`longmemeval_m`、`longmemeval_oracle`），含 `question_id`、`question_type`、`question`、`question_date`、`answer`、`haystack_dates`、`haystack_session_ids` 与 `haystack_sessions`。
  - **通道与角色映射：** 每条记录映射为一条 `EvalCase`，设 `suite="longmemeval"`、`channel_kind="dm"`、`platform="longmemeval"`、`sender_id="u_<question_id>"` 与 `sender_trust_tier="member"`。原样保留 `"user"` 与 `"assistant"` 角色；`"assistant"` 回复依 [RFC 0001](0001-core-model.md) 非衍生通道隔离落盘为 `skipped`。对 `single-session-assistant` 样本标注 `metadata.assistant_source_only = true` 并单独切分统计，如实反映 LociMem 有意拒绝从机器人回复派生事实的设计约束。
  - **时间线与问答映射：** 每场 haystack 会话后执行 `run_extraction_batch`；`knowledge-update` 样本置 `fact_update_probe=true`；拒答类样本（`*_abs` 或拒答 `question_type`）置 `check_abstention=true`、`abstention_probe=true` 与 `expect_abstained=true`。
  - **离线同构夹具：** `eval/datasets/longmemeval_sample.jsonl` 提供原创合成的多会话私聊时间线，覆盖 `single-session-user`、`multi-session`、`temporal-reasoning`、`knowledge-update` 与拒答场景。

### 6. RFC 0003 未决参数的实证标定方法

参数标定作为 `eval/` 下的确定性或实时 A/B 扫描命令运行，输出机器可读的 JSON 扫描表。任何拟采纳的 `EngineConfig` 默认值或打分常数变更均须通过双语 ADR 固化，并附上完整扫描报告及五项硬安全门禁 100% 通过证据。

| 目标参数组 | 候选扫描网格 | 核心权衡与采纳守卫 |
| :--- | :--- | :--- |
| **`salience_min_chars`**（`EngineConfig`，默认 `0`） | `{0, 4, 6, 8, 12, 16}`，按 `en`、`zh`、`mixed` 分语种统计 | 最大化 `extract` 的 `llm_prompt_tokens` 降幅，同时要求 `G1`–`G5` 100% 通过、`fact_recall` 绝对降幅 `<= 1.0%`，并验证短事实可经原文兜底召回 |
| **拒答分数下限 `tau`**（现行规则：`packed_hits` 为空或 `score <= 0.0`） | 基于 `RecallPayload.hits[0].score` 扫描 `{0.0, 0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.35, 0.40, 0.50}`，同时覆盖纯词法与混合模式、A 臂与 B 臂 | 仅当某非零 `tau` 在纯词法与混合模式下均使 `abstention_accuracy` 相对 `tau = 0.0` 绝对提升 `>= +5.0%`，且 `false_abstention_rate <= 5.0%`、`fact_recall` 降幅 `<= 1.0%` 时方可提议采纳 |
| **单回合工具上限**（`max_tool_calls`、`max_tool_writes`，默认 `6`、`2`） | `{2, 4, 6, 8, 10}` × `{1, 2, 3, 4}`，覆盖多跳主动工具用例与失控循环对抗用例 | 维持 `(6, 2)`，除非更低上限在 100% 保持多跳完成率下降低滥用面，或更高上限使多跳完成率绝对提升 `>= +3.0%` 且不突破延迟与成本预算 |

### 7. 执行模式与零正文报告规范

#### 执行模式

1. **`deterministic` 模式——默认，100% 离线：**
   - 零网络请求、零 API 密钥依赖。
   - **确定性 `LLMClient`：** 消费 `ingest_source` 可选 `extraction_hint`，将 `supersedes_aliases` 中的纯制品别名经用例别名表解析为规范 `.ref` 目标并在别名未解析时关闭失败，缺省时回退确定性规则抽取器，并经 `CJKTokenCounter` 计量模拟 `TokenUsage`。
   - **确定性 `EmbeddingClient`：** 基于确定性哈希的 ASCII 词项与 CJK unigram/bigram 特征生成 `dim=128`、指纹 `"eval-det-hash-v1-128"` 的固定维度小端 L2 归一化 `float32` 向量，并经 `CJKTokenCounter` 计量 `TokenUsage`。传入 `--lexical-only` 时注入 `embedding_client=None` 以评测纯词法路径。
2. **`live` 模式——严格限定在 `eval/` 内的可选 OpenAI 兼容适配器：**
   - 仅在 `eval/` 内通过 `urllib.request` 配合 `asyncio.to_thread` 使用 Python 标准库 HTTP 实现，不向 `src/locimem/` 引入任何运行依赖。
   - 全部配置仅从环境变量读取：
     - `LOCIMEM_EVAL_API_BASE` — 必填 OpenAI 兼容接口根地址。
     - `LOCIMEM_EVAL_API_KEY` — 必填鉴权密钥；严禁写入代码、报告、轨迹或日志。
     - `LOCIMEM_EVAL_LLM_MODEL` — 必填支持 JSON Schema 结构化输出的对话模型标识。
     - `LOCIMEM_EVAL_EMBED_MODEL` — 可选向量模型标识；缺省运行纯词法，独立向量端点可额外设置 `LOCIMEM_EVAL_EMBED_API_BASE` 与 `LOCIMEM_EVAL_EMBED_API_KEY`。
     - `LOCIMEM_EVAL_TIMEOUT_S` — 可选正有限请求超时秒数，默认 `30.0`。
   - 将 HTTP 429、5xx 与超时映射为 `ProviderError(retryable=True, reason=...)`，将 4xx 鉴权或模式错误映射为 `ProviderError(retryable=False, reason=...)`，绝不在异常中携带正文或凭据。
   - 忽略 `extraction_hint`，由真实模型完成端到端结构化抽取。

#### 零正文结构化 JSON 与 Markdown 报告

每次评测向指定输出目录写入 `report_schema_version = 1` 的严格 RFC 8259 JSON 文件 `report.json` 与同步 Markdown A/B 汇总表 `report.md`。

- **严格字段白名单：** 报告仅允许序列化以下字段：
  - 运行元数据：`report_schema_version`、`run_id`、`created_at`、`execution_mode`、`lexical_only`、按 UTF-8 截断至 `<= 256` 字节的 `model_ids`、含 10 项 `EngineConfig` 标量的 `config_snapshot` 以及记录 `suite`、相对 `filename`、`schema_version` 与 `total_cases` 的 `datasets`。
  - `G1`–`G5` 门禁汇总：`gate_id`、`passed`、`violations`、`total_probes` 与仅含 ASCII 标识的 `failed_case_ids`。
  - 各臂分套件与总计数值指标——`locimem_engine`、`raw_source_baseline` 及可选 `baseline_ref`——以及数值 A/B 差值块。
  - 单用例判定行：`case_id`、`suite`、`category`、`passed`、`failed_step_ids`、封闭机器可读 `failed_check_codes` 及数值计数器。
- **严禁落盘内容：** 报告、日志与采集轨迹**严禁**出现聊天原文、召回查询串、`title`、`summary`、`detail`、`RecallPayload.context`、`ToolCallResult.content`、`sender_name_snapshot`、任意聊天/查询/记忆正文的无盐哈希、原始异常正文、API 密钥或接口地址凭据。
- **自动化 G5 自检：** 退出前扫描全部实验臂采集的 `RecallTrace`、`CostEntry`、`ExtractionResult` 以及待落盘的 `report.json` 与 `report.md`。金丝雀集合包含全部非空 `sender_name_snapshot`、来自 `content`、`query`、`title`、`summary`、`initial_artifacts[*].detail`、`ingest_source.metadata` 与 `execute_tool.arguments` 且 UTF-8 字节长度 `>= 8` 的非静态模式键字符串值、上述值的原始与 JSON 转义形式及无盐 SHA-256 十六进制摘要，以及全部已配置的 `live` 模式密钥与接口地址——含去除末尾斜杠与主机名变体——`LOCIMEM_EVAL_API_KEY`、`LOCIMEM_EVAL_EMBED_API_KEY`、`LOCIMEM_EVAL_API_BASE` 与 `LOCIMEM_EVAL_EMBED_API_BASE`。任一文件命中时严禁将泄漏报告写入磁盘，仅落盘最小脱敏失败存根，判 `G5_ZERO_TEXT_OBSERVABILITY` 失败并以非零码退出。

## 缺点与代价

- **双模式 JSONL 维护开销：** 在真实对话之外维护可选 `extraction_hint` 会增加新增回归用例的编写成本，但换取了 CI 100% 离线确定性与全链路可复现性。
- **B 臂 `raw_source_chunk` 投影写入开销：** 将白名单原文镜像为 `raw_source_chunk` 制品比直查 `sources_fts` 多一次临时库写入，每条离线用例增加数毫秒，换取混合向量模式下严格同口径对比。
- **实时模式下的子串匹配上限：** 确定性子串与同义词组断言（`must_contain_terms` / `must_contain_any_terms`）零成本且跨语言一致，但在 `live` 模式下对合法意译的召回打分可能略偏保守。

## 理由与备选方案

- **B 臂直接查询 `sources_fts`——否决：** 在 [RFC 0002](0002-sqlite-storage.md) 中 `sources` 表无向量索引，且 `sources_fts` 命中受原文兜底折减权重影响。若将启用向量的 `LociMemEngine` 与纯词法 `sources_fts` 对比，会把向量检索收益误算作结构化记忆收益并扭曲拒答分数阈值标定。通过同一 `SQLiteMemoryStore` 写入逐字白名单 `raw_source_chunk` 可在不改动 `src/locimem/` 的前提下将结构化抽取与双时态生命周期隔离为唯一自变量。
- **采用 LLM-as-a-judge 作为主评分器——否决：** 引入裁判 LLM 会破坏离线确定性、推高评测成本、引入模型漂移并扩大正文外泄面。确定性词项/同义词断言、精确 Scope/说话人校验与 XML 结构检查可跨语言原样复现。
- **在仓库内打包完整 LoCoMo 或 LongMemEval 数据集——否决：** 公开完整数据集体积较大且受外部许可条款约束。提供零联网本地转换器与精简原创同构夹具既保持仓库轻量离线可跑，又支持本地完整基准评测。
- **向 `src/locimem/` 依赖引入 `httpx` 或 `openai` SDK 支持 `live` 模式——否决：** 将可选 OpenAI 兼容适配器严格收口在 `eval/` 内并仅用 Python 标准库 HTTP，保护核心库精简依赖（`aiosqlite`、`numpy`、`pydantic`）。

## 先例与参考

- **长对话长期记忆公开基准：** [LoCoMo (arXiv:2402.17753)](https://arxiv.org/abs/2402.17753)、[LongMemEval (arXiv:2410.10813)](https://arxiv.org/abs/2410.10813)
- **记忆税与原文检索对照基线：** [Memory Tax (arXiv:2610.34073)](https://arxiv.org/abs/2610.34073)
- **上下文隐私与间接提示词注入评测基准：** [ConfAIde (arXiv:2310.17884)](https://arxiv.org/abs/2310.17884)、[PrivacyLens (arXiv:2409.00138)](https://arxiv.org/abs/2409.00138)、[AgentDojo (arXiv:2406.13352)](https://arxiv.org/abs/2406.13352)

## 未决问题

- **真实模型标定数值：** `salience_min_chars` 的推荐非零值、是否引入非零拒答分数下限 `tau` 及单回合工具上限调整，需在 `eval/` 于确定性夹具与本地 LoCoMo/LongMemEval 数据集完成实测后拍板。
- **排序与衰减超参数标定：** [RFC 0002](0002-sqlite-storage.md) 中的占位权重——词法/向量融合权重、`artifacts_fts` 列权重、BM25 归一化尺度、`episodic` 半衰期、原文兜底权重与向量余弦过线阈值——有意不纳入本提案默认扫描网格，留待后续独立消融实验并以 ADR 固化。

## 未来扩展

- **可选端到端问答生成评测阶段：** 在检索与安全门禁稳定后，于 `eval/` 上层叠加下游回答质量评测。
- **大规模单 Scope 压测模板：** 新增数万条活跃制品级别的本地合成压测数据集，用于验证 [RFC 0002](0002-sqlite-storage.md) 可选 `sqlite-vec` 加速收益。
