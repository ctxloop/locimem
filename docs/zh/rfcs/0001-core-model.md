[English](../../en/rfcs/0001-core-model.md) · 中文

# RFC 0001：核心模型与隔离协议

- **提案标识（Proposal Name）**：`core_model`
- **发起日期（Start Date）**：`2027-01-01`
- **状态（Status）**：`Accepted`
- **RFC PR**：*（发起 PR 后补充链接）*
- **关联 Issue（Tracking Issue）**：*（可选）*

## 概要

本提案定义 **LociMem** 的核心领域模型、多租户四象限隐私与写权限隔离模型、双时态记忆生命周期、缓存友好的召回载荷、Agent 主动工具权限契约以及粗粒度纯数据接口，在零聊天宿主耦合的前提下确立嵌入式 IM 长期记忆引擎的公开架构边界。

## 动机

面向单人助手设计的长期记忆引擎在 IM 群聊与私聊场景下普遍面临五类失效问题：

1. **跨上下文隐私泄漏：** 同一用户同时在私聊与多个群聊中与机器人互动，仅靠提示词约束无法阻止私聊事实泄漏至群聊回复。
2. **多说话人归因错乱：** 群成员频繁修改群昵称或使用相近名片；以显示昵称为主键存储个人记忆会在多人穿插对话中串人。
3. **记忆投毒、刷屏灌水与自回声退化：** 普通群聊消息可注入伪造人设指令、冒充他人改写个人偏好、篡改或退役高权威群约束与事实，或用噪音灌满公共群记忆；把机器人自身回复也存为可召回事实源会引发幻觉自喂环路，朴素摘要则会洗白不可信来源。
4. **事实静默漂移与记忆税：** 原地覆盖旧事实会丢失历史时间线并导致误抽无法回滚；丢弃原文检索则会造成细节丢失，即“记忆税”。
5. **宿主与存储耦合：** 将机器人框架对象或 LLM 回调传入存储与检索层，会把核心记忆逻辑锁死在单一宿主上，也阻碍后端独立替换与跨语言可移植性。

本提案在编写存储引擎或宿主适配器之前，先在领域模型与接口层确立这些不变量。

## 使用层说明

### 核心概念

- **租户（`tenant_id`）、空间（`scope_id`）与过滤器（`ScopeFilter`）：** `tenant_id`（默认 `"default"`）与 `scope_id` 构成双层隔离边界；`ScopeFilter` 以精确 `scope_id` 与字面前缀列表统一驱动读授权、限流统计与物理清除。
- **原始来源（`SourceEvent`）、记忆制品（`Artifact`）与溯源链（`ArtifactLineage`）：** `SourceEvent` 与派生 `Artifact` 物理分离；`Artifact` 出生即冻结，通过单事务 `superseded_by` 构成无环 N→1 演进森林；`ArtifactLineage` 绑定不可变 `origin_sender_id`、`origin_trust_tier` 与可选 `source_id`。
- **信任层级（`TrustTier`）：** 宿主基于平台鉴权带外传入的有序权限等级 `untrusted < member < scope_admin < system`，绝不从消息正文推断。

### 四象限 Scope 模型

`IMScopePolicy` 将记忆隔离为四个封闭空间（完整写权限与变更矩阵见第 3 节）：

- `persona:{persona_id}`：同人设只读共享，仅 `system` 可写。
- `group:{platform}:{group_id}`：当前群可见，`constraint` 限本群 `scope_admin`/`system`，`member` 仅可写 `episodic` 普通 `fact` 且仅改自身唯一来源条目。
- `group:{platform}:{group_id}:user:{sender_id}`：当前群可见并按不可变 `sender_id` 归因；所有角色仅限写 `fact`（在线群写归一化为 `member`）；本群 `scope_admin` 对他人 `:user:` 仅可软退役不可替代。
- `dm:{platform}:{sender_id}`：仅该用户私聊可见，**严禁召回至任何群聊**，仅本人私聊或 `system` 可写。

### 端到端行为示例

1. **私聊零泄漏：** Alice 在 `dm:im:u_alice` 写入的事实与原文，在 100 号群 `group:im:100` 召回时被 `read_filter` 彻底排除，存储查询层不可触及。
2. **多说话人归因与链式替代：** Alice 改昵称后在 100 号群更新居住地时，单事务插入新条 `M2`、置旧条 `M1.superseded_by = M2` 并保持 `M1.status == "active"`，同群 Bob 仍按不可变 `sender_id="u_alice"` 召回最新事实。
3. **防群聊投毒与灌水：** 普通群员试图写 `persona:`、群 `constraint`、他人 `:user:` 或改他人 `fact` 均被 `IMScopePolicy` 拒绝；高频灌水由写入前限流、`episodic` 衰减与截断前 `max_per_sender` 共同封顶。
4. **缓存友好临时注入与防注入隔离：** 在线召回返回 `RecallPayload`，以显式不可信数据边界与独立转义标签封装记忆，经临时通道注入而不改写静态系统前缀；受信任 `abstention_hint` 渲染在不可信边界之外。

### 三层删除语义

| 层级 | 操作或状态 | 触发方 | 召回行为与可逆性 |
| :--- | :--- | :--- | :--- |
| **1. 事实过时** | 被替代旧 `Artifact` 原子置位 `superseded_by`、`status` 保持 `"active"`；新 `Artifact` 同事务落盘 | 后台抽取器或经授权的事实更新/管理员纠正 | 旧条目退出常规召回；保留于不可变替代演进链可供正反向审计与追加式回滚 |
| **2. 制品软退役** | 通过 `memory_retire` 置 `Artifact.status="retired"` | 经变更鉴权的 Agent 主动工具或特权运维 | 退出常规召回且不改写 `superseded_by`，保留原制品、溯源与向量；支持 `restore_artifact` 无损恢复 |
| **3. 物理清除（Scope 级）** | 经 `ScopePolicy.purge_filter` 解析后调用 `purge_scopes` | **仅特权管理接口或 CLI，严禁暴露给 LLM** | 单事务不可逆硬删命中 `ScopeFilter` 的全部记忆与原文数据（整群清除同步覆盖 `group:...:user:` 前缀） |

## 技术设计说明

### 1. 标识符、规范 Scope 语法与跨语言值类型不变量

- **UUIDv7 主键：** 所有持久化主键——`source_id`、`artifact_id` 与 `trace_id`——**必须**为 RFC 9562 UUIDv7，统一编码为 36 字符小写连字符 UTF-8 字符串，例如 `"0194f0a2-7b1c-7000-8000-000000000001"`。接口边界严格拒绝大写与非 v7 输入；生成器满足同毫秒单调递增，确保跨语言字典序与创建时间序一致。
- **禁止暴露内部行号：** 内部存储行号（如 `rowid`）**严禁**出现在公开模型、接口签名、日志或业务外键中。
- **带时区 UTC 时间戳与精度：** 所有跨越公开 API 与存储接口的时间戳**必须**为带时区的 UTC 时间，至少保留微秒（µs）精度并按瞬时点精确比较；无时区时间在边界拒绝，非 UTC 偏移合法时间戳归一化为 UTC。
- **严格 JSON、有限浮点与向量不变量：**
  - 跨公开 API 与存储接口传递的值**必须**仅为基础标量、结构化边界模型、RFC 8259 严格 UTF-8 JSON 容器或小端 L2 归一化 `float32` 向量，禁止语言绑定序列化格式。
  - 所有 JSON 容器（`metadata`、`detail`、`StructuredLLMResponse.data`）禁止 `NaN`、`Infinity` 与孤立 UTF-16 代理项；所有边界 `float` 字段一律要求有限。
  - 任何向量字节串**必须**非空、字节长度为 `4` 的倍数、分量有限且按 `float64` 累加的 L2 范数满足 `|norm - 1.0| <= 1e-3`（拒绝零向量与次正规下溢）。同一 `embedding_fingerprint` 下持久化向量字节长度必须一致，检索端亦须校验指纹与维度一致。
- **字符串比较、字符集与 UTF-8 字节上限：**
  - 字符串精确比较与排序采用区分大小写的原始 UTF-8 字节序，不做 Unicode NFC/NFD 归一化。
  - `tenant_id`、`platform`、`persona_id`、`group_id`、`sender_id` 必须非空，禁止控制字符（`Cc`，含 NUL）、Unicode 双向格式化字符（`Cf`）、纯空白或首尾空白。
  - 标识符 UTF-8 字节上限：`tenant_id <= 64`、`platform <= 32`、`persona_id` / `group_id` / `sender_id` 各 `<= 128`、编码后 `scope_id` / `scope_prefix <= 512`、`family <= 64`、`embedding_fingerprint <= 256`。
  - 文本字段 UTF-8 字节上限：`SourceEvent.content <= 16384`、`title <= 256`、`summary <= 4096`。
  - 格式约束：`platform` 为 `^[a-z][a-z0-9_-]*$`；`family` 为 `^[a-z][a-z0-9_]*$`。
- **规范 Scope 双语法分离与回环校验：**
  - 拼接任意 `scope_id` 或 `scope_prefix` 时，组件中所有超出 RFC 3986 非保留字符集 `[A-Za-z0-9._~-]` 的 UTF-8 字节**必须**采用大写百分号编码（`%XX`）。
  - 独立标识字段——`tenant_id`、`sender_id` 与 `origin_sender_id`——一律存储未编码的原始 UTF-8 文本；百分号编码仅用于 `scope_id`、`scope_prefix` 及面向 LLM 的归因元数据出口。
  - 三条规范文法：① `segment` 解码为合法非空 UTF-8 后重编码须逐字节一致；② `scope_id = segment *(":" segment)`，禁止空段与首尾 `:`；③ `scope_prefix = segment *(":" segment) ":"`，剥离末尾 `:` 后满足 `scope_id` 语法。
- **外部引用与文本规范化约定：**
  - `"source"` 与 `"all"` 为 `family` 保留字。派生记忆引用为 `FAMILY/ID`，当前核心族为 `"atomic_memory"`；原文命中引用为 `source/{source_id}`。
  - `title` 将全部换行字符 `\r\n`、`\r`、`\n`、`U+2028`、`U+2029` 折叠为空格并剔除 `Cc`/`Cf`/零宽字符；`summary` 将非 `\n` 换行规范化为 `\n` 并剔除其余非 `\n` `Cc`/`Cf`/零宽字符。

### 2. 核心领域模型

所有公开 API 边界模型启用严格字段校验并拒绝未知字段：

- **`TrustTier`：** 有序权限等级 `untrusted < member < scope_admin < system`，由宿主基于平台鉴权传入，绝不从正文推断。
- **`DecayPolicy`：** `none` 或 `episodic`，完全由确定性规则决定：所有 `"constraint"` 及 `persona:{persona_id}` 下的全部记忆统一使用 `none`，其余 `"fact"` 一律使用 `episodic`。衰减仅压低排序权重，绝不自动物理删库。
- **`ArtifactKind`：** 封闭全局治理枚举 `"fact"` 或 `"constraint"`，决定写权限门槛与衰减策略。
- **`ArtifactStatus`：** `active` 或 `retired`。事实过时由 `Artifact.superseded_by` 表达。
- **`ProcessedState`：** `pending`、`processed`、`skipped` 或 `failed`。
- **`SourceEvent`：**（纯聊天原文输入记录）
  - `source_id: str` — UUIDv7 标识。
  - `tenant_id: str` — 租户边界，默认 `"default"`。
  - `scope_id: str` — 通道所属数据源边界 Scope（群聊 `group:{platform}:{group_id}`，私聊 `dm:{platform}:{sender_id}`）。
  - `sender_id: str` — 不可变原始说话人标识（未编码原值）。
  - `sender_name_snapshot: str | None` — 入库时的显示昵称快照，仅用于内部可读展示。
  - `sender_trust_tier: TrustTier` — 调用方传入的聊天说话人信任层级（严禁 `TrustTier.system`）。
  - `role: str` — `"user"` 或 `"assistant"`。
  - `content: str` — 去空白非空、不超过 16384 UTF-8 字节的原始消息正文。
  - `metadata: dict[str, Any]` — 严格 UTF-8 JSON 对象。
  - `processed_state: ProcessedState` — 抽取状态，默认 `"pending"`。
  - `created_at: datetime` — 带时区的 UTC 创建时间。
- **`Artifact`：** 扁平不可变核心实体；内容、权威与归属字段一经创建永不修改，仅生命周期状态、`superseded_by` 与显式访问强化字段随原子操作更新。
  - `artifact_id: str`、`tenant_id: str`、`scope_id: str`、`family: str`、`kind: ArtifactKind`
  - `title: str`（`<= 256` 字节，无换行）、`summary: str`（`<= 4096` 字节，允许 `\n`）、`detail: dict[str, Any]`（严格 JSON，按需展开）
  - `valid_from: datetime` — 无显式业务时间时，抽取自聊天原文默认取来源消息 `created_at`，无原文主动写入默认取 `created_at`；`superseded_by: str | None` — N→1 替代演进唯一持久化边，失效时刻由继任者 `created_at` 定义。
  - `confidence: float`（`[0.0, 1.0]`）、`strength: float`（`> 0.0`）、`last_accessed_at: datetime | None`
  - `status: ArtifactStatus`、`decay_policy: DecayPolicy`、`trust_tier: TrustTier`（`> TrustTier.untrusted`）、`created_at: datetime`
  - **生命周期不变量：** ① 不可同时 `status == "retired"` 与 `superseded_by is not None`；② `superseded_by` 不可指向自身。
  - **新建初始态不变量：** `status == "active"`、`superseded_by is None`、`last_accessed_at is None`。
- **`ArtifactLineage`：** 4 字段公开溯源与归因记录。
  - `artifact_id: str` — 所属制品 UUIDv7。
  - `source_id: str | None` — 可选证据来源 `SourceEvent` UUIDv7；由聊天原文抽取或携带 `trigger_source_id` 触发时必填，无聊天原文触发的主动写入或 `system` 后台写入为 `None`。
  - `origin_sender_id: str` — 必填非空的未编码不可变原始说话人标识；`system` 操作取对应操作者标识。
  - `origin_trust_tier: TrustTier` — 原始来源信任层级，**严格满足 `> TrustTier.untrusted`**。
  - **溯源归属与防洗白不变量：**
    1. 持久化溯源记录继承所属 `Artifact` 的 `(tenant_id, scope_id)`；同一 `Artifact` 提交项内，非空 `source_id` 禁止重复，无源记录（`source_id is None`）按 `origin_sender_id` 禁止重复。
    2. 凡 `source_id` 非空，存储层提交时强制校验 `source` 存在、满足白名单 `role == "user"` 且 `sender_trust_tier > TrustTier.untrusted`、`source.scope_id == source_scope_id`、`origin_sender_id == source.sender_id` 且 `origin_trust_tier == source.sender_trust_tier`。
    3. 任何写入均无条件校验 `artifact.trust_tier <= min(l.origin_trust_tier)`。

**非衍生通道隔离不变量：**
1. 原文全文检索投影、待抽队列 `list_pending_sources`、原文兜底通道与 `ArtifactLineage.source_id` 统一采用同一白名单：仅允许 `role == "user"` 且 `sender_trust_tier > TrustTier.untrusted` 的 `SourceEvent`。
2. 凡 `role == "assistant"` 的机器人回复或 `sender_trust_tier == TrustTier.untrusted` 的不可信消息，允许通过 `append_source` 落盘供审计与回放，但**必须**强制置为 `processed_state="skipped"` 且**严禁**写入原文全文检索投影、**严禁**进入待抽队列、**严禁**作为原文兜底命中或经 `get_evidence("source/{source_id}")` 返回、**严禁**作为 `ArtifactLineage.source_id` 引用。

### 3. `ScopePolicy` 与 `IMScopePolicy` 契约

为保证存储与检索层不写死 IM 字符串规则，所有 `"dm:"`、`"group:"` 与 `"persona:"` 的构造与语义解析全部收口在单一粗粒度策略接口 `ScopePolicy[Ctx]` 内，`IMScopePolicy` 绑定 `IMAccessContext` 实现该接口。

**策略边界类型：**

- **`IMAccessContext`：** `tenant_id`（默认 `"default"`）、`channel_kind`（`"group"` / `"dm"` / `"system"`）、`platform`（`group`/`dm` 必填，`system` 可空）、`persona_id`（默认 `"default"`，后台抽取反解上下文为 `None`，仅用于在线隔离同租户不同人设的只读 `persona:`）、`group_id`（仅 `group` 必填，其余必为 `None`）、`sender_id`（必填原始值）、`sender_trust_tier`。
- **`ScopeFilter`：** `tenant_id`、`exact_scopes: tuple[str, ...]`、`scope_prefixes: tuple[str, ...]`；`exact_scopes` 与 `scope_prefixes` 不可同时为空，前缀必须按字面字节前缀匹配。
- **`MutationAction`：** `"supersede"`（链式替代）或 `"retire"`（可逆软退役）。
- **`ArtifactMutationTarget`：** `tenant_id`、`scope_id`、`kind`、`trust_tier`、`origin_sender_ids`（去重 UTF-8 升序非空元组）。
- **`WriteDecision`：** `allowed`、`effective_trust_tier`、`effective_decay_policy`、`reason`；当 `allowed=False` 或 `action == "retire"` 时两项生效字段固定为 `None`。

**`ScopePolicy[Ctx]` 操作契约：**

| 操作 | 输入 | 输出 | 契约语义 |
| :--- | :--- | :--- | :--- |
| `read_filter` | `ctx: Ctx` | `ScopeFilter` | 将在线会话上下文解析为精确 Scope 与字面前缀；`IMScopePolicy` 拒绝 `channel_kind="system"` 或 `persona_id is None` 并抛 `ValidationError` |
| `extraction_filter` | `ctx: Ctx` | `ScopeFilter` | 返回单通道后台抽取去重召回专用的 `ScopeFilter`，仅覆盖当前群或当前私聊写域，严禁含 `persona:` 或跨通道 `dm:`；拒绝 `system` 与 `untrusted` |
| `purge_filter` | `tenant_id: str`、`scope_id: str` | `ScopeFilter` | 将特权物理清除目标解析为完整数据源边界，整群覆盖 `group:{p}:{G}` 与前缀 `group:{p}:{G}:user:`；拒绝非四象限 Scope 或单独清除 `:user:` 子空间 |
| `channel_scope` | `ctx: Ctx` | `str` | 将在线会话上下文构造为通道原文规范 `scope_id`，即 `group:{p}:{G}` 或 `dm:{p}:{self}`；拒绝 `channel_kind="system"` |
| `write_scope` | `ctx: Ctx`、`visibility: Literal["self", "shared"]` | `str` | 将在线会话的 `visibility` 映射为规范目标 `scope_id`；私聊传 `"shared"`、未知值或 `system` 通道抛 `ValidationError` |
| `context_from_source` | `source: SourceEvent` | `Ctx` | 从合法通道（`group` / `dm`）的 `role == "user"` 且 `sender_trust_tier > untrusted` 原文反解 `persona_id=None` 的抽取上下文；非法源抛 `ValidationError` |
| `authorize_write` | `ctx: Ctx`、`scope_id: str`、`kind: ArtifactKind` | `WriteDecision` | 对合法上下文执行新建制品的同源通道与 `TrustTier` 写权限判定，返回生效权限等级与确定性衰减策略；非法 `kind` 抛 `ValidationError` |
| `authorize_mutation` | `ctx: Ctx`、`target: ArtifactMutationTarget`、`action: MutationAction`、`new_kind: ArtifactKind \| None = None` | `WriteDecision` | 首位校验租户一致，按 `action` 校验通道边界、目标权限层级与来源归属，`supersede` 支持通过可选 `new_kind` 类型升格，用于链式替代与 `memory_retire` |

**同源通道 × `TrustTier` 写权限矩阵（允许格的 `effective_decay_policy` 统一按第 2 节确定性规则填充）：**

| 会话通道 | `TrustTier` | `persona:{persona_id}` | 当前群 `group:{p}:{G}` `constraint` | 当前群 `group:{p}:{G}` `fact` | 当前群 `group:{p}:{G}:user:{self}` | 他人 `user:{other}` 或其他群 `G2` | 本人 `dm:{p}:{self}` | 他人 `dm:` |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `group` `G` | `untrusted` | 否 | 否 | 否 | 否 | 否 | 否 | 否 |
| `group` `G` | `member` | 否 | 否 | 是：`member` | 仅 `fact`（`member`） | 否 | **否** | 否 |
| `group` `G` | `scope_admin` | **否** | **是：限本群 `G`** | 是：`scope_admin` | **仅 `fact`（归一化为 `member`）** | 否 | **否** | 否 |
| `dm` | `untrusted` | 否 | 否 | 否 | 否 | 否 | 否 | 否 |
| `dm` | `member` | 否 | **否** | **否** | **否** | 否 | 是（`fact` / `constraint`） | 否 |
| `system` | `system` | **是** | 是 | 是 | **仅 `fact`（归一化为 `member`）** | 是（`:user:` 仅 `fact` 且归一化为 `member`） | 是（归一化为 `member`） | 是（归一化为 `member`） |

**`IMScopePolicy` 默认拒绝不变量：**

1. **四象限封闭文法与通道配对：**
   - 合法 `scope_id` 封闭为 `persona:<seg>`、`dm:<seg>:<seg>`、`group:<seg>:<seg>` 与 `group:<seg>:<seg>:user:<seg>`。
   - `system` 通道必配 `TrustTier.system` 且 `group_id is None`；`group` 通道禁配 `system` 且 `platform`/`group_id` 必填；`dm` 通道仅允许 `untrusted`/`member` 且 `group_id is None`。
   - 非法 `IMAccessContext` 或解析入参抛 `ValidationError`；合法上下文下的越权目标由 `authorize_write` / `authorize_mutation` 返回 `WriteDecision(allowed=False)`。
2. **在线与后台抽取读隔离：** `group` 通道 `read_filter` 仅授权 `persona:{persona_id}`、`group:{p}:{G}` 与前缀 `group:{p}:{G}:user:`，严禁含任何 `dm:`；`dm` 通道仅授权 `persona:{persona_id}` 与 `dm:{p}:{self}`。单次后台抽取限定单一通道 `scope_id`，先经 `context_from_source(source)` 反解上下文，再去重召回仅用 `extraction_filter(ctx)`。
3. **同源通道硬绑定与群内 `:user:` 限制：** 群聊绝不写 `dm:` 或他群；私聊绝不写任何 `group:`。包括 `system` 在内，所有角色向 `:user:` 均仅允许写 `fact`，且在线群聊向 `:user:{self}` 写入统一归一化为 `TrustTier.member`，防止管理员卸任后在自己 `:user:` 空间自我锁死。
4. **跨群人设保护：** 仅 `channel_kind="system"` 且 `TrustTier.system` 可写 `persona:{persona_id}`。
5. **目标与动作感知的变更鉴权：** `authorize_mutation` 首位校验 `ctx.tenant_id == target.tenant_id` 与 `ctx.sender_trust_tier >= target.trust_tier`：
   - `action == "supersede"`：同时通过 `authorize_write` 校验；共享群 `group:{p}:{G}` 内 `member` 仅可替代 `origin_sender_ids == (ctx.sender_id,)` 的自身唯一来源 `member` 级 `fact`；本群 `scope_admin` 严禁替代他人 `:user:{other}`；`system` 编辑 `dm:`/`:user:` 保持 `member`，编辑共享群旧 `member`/`scope_admin` 置 `scope_admin` 以防锁死群管。
   - `action == "retire"`：满足同源与归属基线，并额外允许本群 `scope_admin` 对同群他人 `:user:{other}` 的 `member` 级条目执行可逆软退役，但仍禁操作 `system` 级条目、禁跨群、禁触碰 `dm:` 与 `persona:`。
6. **抽取后与主动工具强制鉴权及说话人绑定：** 每条新建或变更均须通过 `IMScopePolicy` 鉴权，绝不信任 LLM 输出的 `scope_id` 或 `trust_tier`。非 `system` 写入引用 `source_id` 时须满足 `source.scope_id == channel_scope(ctx)`；写入个人空间（`:user:{self}` 或 `dm:`）时所有 `ArtifactLineage.origin_sender_id` 须等于 `ctx.sender_id`；写入共享群时证据中须至少包含 `ctx.sender_id`。
7. **零例外禁止来源洗白：** 任何写入均强制校验 `artifact.trust_tier <= min(l.origin_trust_tier)`；若被截断后低于目标写入门槛则拒绝写入。管理员采纳群员提议立规时，新群规的证据仅关联管理员自己的拍板原话，不混入低权原话。

### 4. 生命周期、防灌水与清理不变量

- **常规召回与双时态演进：** 仅 `status == "active"` 且 `superseded_by is None` 的 `Artifact` 进入常规召回；更新、纠正、N→1 合并与回滚统一通过单事务 `commit_artifacts` 置旧条 `superseded_by`，前置态冲突抛 `ConflictError` 且绝不静默覆盖。
- **零被动强化：** 在线 `recall` 与 `memory_search` **严禁**更新 `strength` 或 `last_accessed_at`。仅非 `untrusted` 读取方通过 `memory_read_evidence` 展开活跃有效制品时触发 `record_explicit_access`；群内 `member` 条目若读取方命中 `origin_sender_ids` 则跳过防自刷，并发 `last_accessed_at` 取较新值。
- **群内防灌水两道防线：** ① `member` 写入前按合并主群与 `:user:{self}` 的 `ScopeFilter` 调用 `count_recent_writes(..., trust_tier=TrustTier.member)` 限流；② 群 `member` 事实强制 `episodic` 衰减，群检索在按 `limit` 截断前对 `member` 施加 `max_per_sender` 槽位封顶（`scope_admin`/`system` 豁免）。
- **抽取状态与清理不变量：** `SourceEvent.processed_state` 仅在 `pending` / `skipped` / `processed` / `failed` 四态迁移，任务取消信号原样透传且绝不翻态为 `failed`；`prune_unreferenced_sources` 仅删过期终态且全租户无 `ArtifactLineage` 引用的原文；`purge_scopes` 对完整边界先子后父单事务硬删（残缺边界抛 `ValidationError`），各方法细则见第 5 节表。

### 5. 粗粒度纯数据接口

存储、检索与模型调用均收口在异步粗粒度纯数据接口背后（仅 `TokenCounter.count` 与 `Clock.now` 为同步函数），存储与检索层不接收宿主对象或 LLM 回调，且所有时间基准由调用方经注入 `Clock` 显式传入。

#### 统一领域错误契约

| 异常 / 返回约定 | 触发条件 | 调用方语义 |
| :--- | :--- | :--- |
| **`ValidationError`** | 违反第 1–4 节或方法契约的任意边界输入、向量维度/范数、溯源白名单、防洗白、状态合法性或 `purge_scopes` 完整边界校验 | 不可重试，直接失败 |
| **`NotFoundError`** | 定点写或状态变更目标在 `(tenant_id, scope_id)` 中不存在（`supersedes`、`retire_artifact`、`restore_artifact`） | 目标不存在，不重试 |
| **`ConflictError`** | 主键冲突（重复 `source_id` 或 `artifact_id`）或生命周期状态前置条件冲突（替代或再退役非活跃条目；恢复已活跃条目） | 并发/状态冲突，重读重试或中止 |
| **`StorageError`** | 底层存储与检索基础设施故障，携带 `retryable: bool` 与机器可读 `reason`；严禁裸数据库驱动异常越过协议边界 | Fail-Closed 或有界重试 |
| **`ProviderError`** | `LLMClient` 与 `EmbeddingClient` 调用故障，携带 `retryable: bool` 与机器可读 `reason` | 降级或转终态 `failed` |
| **无侧信道返回 `None` / 无操作** | `get_artifact` 对不存在或无权返回 `None`；`get_evidence` 对不存在、无权或畸形 `ref` 返回 `None`；`update_source_state` 遇目标已被并发清除时安全无操作 | 避免泄露跨 Scope 存在性与竞态误报 |

宿主运行时任务取消信号（cancellation）必须原样透传，绝不包装为 `StorageError` 或 `ProviderError`。

#### 共享边界模型

- **`UpdateSourceStateRequest`：** `tenant_id`、`scope_id`、`source_id`、`processed_state`。
- **`ExplicitAccessRequest`：** `tenant_id`、`scope_id`、`artifact_id`、`accessed_at`（UTC）、`strength_delta`（`> 0.0`）、`max_strength`（可选 `> 0.0`）。
- **`ArtifactState`：** `artifact`、`origin_sender_ids`（去重 UTF-8 升序非空元组）。
- **`EmbeddingPayload`：** `vector`（合法小端 L2 归一化 `float32` 字节串）、`embedding_fingerprint`（非空模型与维度指纹，`<= 256` 字节）。
- **`ArtifactCommitItem`：** `artifact` 须满足新建初始态；`lineages` 为非空元组，非空 `source_id` 不重复、无源记录按 `origin_sender_id` 不重复，且满足 `artifact.trust_tier <= min(l.origin_trust_tier)`；可选去重 `supersedes: tuple[str, ...]`；`embedding: EmbeddingPayload | None`；`source_scope_id: str | None` 当且仅当任一 `lineage.source_id` 非空时必填，无源时须为 `None`。
- **`CommitArtifactsRequest`：** `tenant_id`、`items` 与可选去重 `mark_sources_processed: tuple[str, ...]`；`items` 为非空元组，项间 `artifact_id` 互异、跨项 `supersedes` 无冲突且禁止批内互引、同指纹向量维度一致；`mark_sources_processed` 同事务将白名单聊天原文置为 `processed`。
- **`EvidenceRecord`：** `record_type`（`"artifact"` / `"source"`）、`ref`、`scope_id`、`family`、`artifact_kind`、`trust_tier`、`origin_sender_ids`、`status`、`valid_from`、`superseded_by`、`created_at`、`detail` 与 `sources`；`sources` 去重、按 `(created_at ASC, source_id ASC)` 排序并排除 `assistant`/`untrusted`。
- **`SearchRequest`：** `scope_filter: ScopeFilter`、`now: datetime`（UTC）、`query: str`、`query_embedding: EmbeddingPayload | None`、`families: tuple[str, ...] | None`（非空且仅过滤 `Artifact`）、`limit: int`（`>= 1`）、`include_sources: bool`、`max_per_sender: int | None`（`>= 1`）。
- **`SearchHit`：** `record_type`、`ref`、`scope_id`、`family`、`artifact_kind`、`origin_sender_ids`、`trust_tier`、`title`、`summary`、`score`、`score_breakdown`、`valid_from`、`created_at`。
- **`SearchResponse`：** `hits`、`total_candidates`（`>= len(hits) + capped_hits`）、`capped_hits`、`latencies_ms`；`hits` 按 `(-score, ref)` UTF-8 升序排序。
- **`TokenUsage`：** `prompt_tokens`、`cached_tokens`（`<= prompt_tokens`）、`completion_tokens`。
- **`EmbeddingResponse`：** `model_id`、`vectors`（非空等长合法向量列表）、`embedding_fingerprint`、`usage: TokenUsage | None`。
- **`StructuredLLMResponse`：** `model_id`、`data`（严格 JSON 对象）、`usage: TokenUsage | None`。

#### `MemoryStore`

单一存储后端同时实现 `MemoryStore` 与 `SearchIndex`；面向 LLM 的工具层绝不注册特权管理操作 `restore_artifact`、`prune_unreferenced_sources` 与 `purge_scopes`。

| 操作 | 输入 | 输出 | 契约语义 |
| :--- | :--- | :--- | :--- |
| `append_source` | `source: SourceEvent` | `None` | 原子持久化聊天原文（主键冲突抛 `ConflictError`）；对 `role == "assistant"` 或 `sender_trust_tier == TrustTier.untrusted` 强制置 `processed_state="skipped"`；仅当 `role == "user"` 且 `sender_trust_tier > TrustTier.untrusted` 时同步写入原文全文索引 |
| `get_artifact` | `scope_filter: ScopeFilter`、`artifact_id: str` | `ArtifactState \| None` | 畸形 `artifact_id` 抛 `ValidationError`；在 `ScopeFilter` 授权范围内返回制品状态与归因，不存在或无权返 `None` |
| `count_recent_writes` | `scope_filter: ScopeFilter`、`origin_sender_id: str`、`since: datetime`、`trust_tier: TrustTier \| None = None` | `int` | 统计命中 `scope_filter`、`created_at >= since`、溯源含 `origin_sender_id` 且（可选）匹配 `trust_tier` 的去重 `artifact_id` 数量（不论 `status` 与 `superseded_by`） |
| `commit_artifacts` | `request: CommitArtifactsRequest` | `list[Artifact]` | 单事务原子批量提交：① 按第 2 节校验 `lineages` 溯源白名单、归属与零例外防洗白；② 校验全部 `supersedes` 同 `(tenant_id, scope_id, family)`、活跃有效且时间非倒退，原子置旧条 `superseded_by`；③ 落盘新 `Artifact`、溯源、同指纹同维度向量与检索投影；④ 校验并置 `mark_sources_processed`（同租户白名单 `user` 原文）为 `processed` |
| `get_evidence` | `scope_filter: ScopeFilter`、`ref: str` | `EvidenceRecord \| None` | 对 `FAMILY/ID` 校验 `FAMILY == Artifact.family` 并返回无损详情与经同 `ScopeFilter` 过滤（白名单 `user`）的关联原文；对 `source/{source_id}` 仅允许白名单 `user` 原文；不存在、无权或畸形 `ref` 返回 `None` |
| `record_explicit_access` | `request: ExplicitAccessRequest` | `None` | 纯机械显式强化原语：仅对 `status == "active"` 且 `superseded_by is None` 条目推进 `last_accessed_at`（取较新值）并按 `strength_delta` 封顶递增 `strength`（受 `max_strength` 约束）；未命中安全无操作 |
| `retire_artifact` | `tenant_id: str`、`scope_id: str`、`artifact_id: str` | `Artifact` | 原子软退役活跃有效制品：置 `status="retired"`，保留 `superseded_by`、溯源与向量 |
| `list_pending_sources` | `tenant_id: str`、`limit: int`、`scope_id: str \| None = None` | `list[SourceEvent]` | 返回租户内或指定 `scope_id` 下 `processed_state == "pending"` 的白名单 `user` 原文，按 `(created_at ASC, source_id ASC)` 排序取前 `limit` 条 |
| `update_source_state` | `request: UpdateSourceStateRequest` | `None` | 原子更新指定 `(tenant_id, scope_id, source_id)` 的 `processed_state`；禁止 `assistant`/`untrusted` 改离 `"skipped"`；目标已被并发清除时安全无操作 |
| `restore_artifact` | `tenant_id: str`、`scope_id: str`、`artifact_id: str` | `Artifact` | 特权操作：原子将 `"retired"` 制品恢复为 `"active"` |
| `prune_unreferenced_sources` | `tenant_id: str`、`scope_id: str`、`older_than: datetime` | `int` | 特权操作：原子清理指定 Scope 内过期终态且在全 `tenant_id` 无任何 `ArtifactLineage` 引用的原文及原文索引，返回清理条数 |
| `purge_scopes` | `scope_filter: ScopeFilter` | `int` | 特权操作：按先子后父单事务硬删命中完整 `ScopeFilter` 的全部记忆与原文（边界外仍有存活溯源引用待删记录时抛 `ValidationError`），返回硬删的 `artifacts + sources` 总条数 |

#### `SearchIndex`

| 操作 | 输入 | 输出 | 契约语义 |
| :--- | :--- | :--- | :--- |
| `search` | `request: SearchRequest` | `SearchResponse` | 单次粗粒度混合检索：① 按 `ScopeFilter`、活跃有效条件（原文仅白名单 `user`）与 `request.now` 过滤打分并按 `ref` 去重得到 `total_candidates`（向量不匹配自动降级词法；词法查询安全转义）；② 全局按 `(-score, ref)` UTF-8 字节序确定性排序；③ 顺序施加可选 `max_per_sender`（仅 `member`，统计 `capped_hits`）；④ 达到 `limit` 提前截断。纯空白 `query` 且无 `query_embedding` 返回空结果 |

`MemoryStore` 与 `SearchIndex` 是同一事务性存储后端的读写立面；任何写提交后对后续检索立即可见。

#### 调用方注入的模型、计数与时钟接口

| 接口与操作 | 输入 | 输出 | 契约语义 |
| :--- | :--- | :--- | :--- |
| `EmbeddingClient.embed` | `texts: Sequence[str]` | `EmbeddingResponse` | 异步批量生成小端 L2 归一化 `float32` 向量，返回 `model_id`、等长向量列表、`embedding_fingerprint` 与可选 `TokenUsage` |
| `LLMClient.generate_structured` | `messages: Sequence[Mapping[str, Any]]`、`output_schema: Mapping[str, Any]` | `StructuredLLMResponse` | 异步结构化生成，返回 `model_id`、严格 JSON `data` 与可选 `TokenUsage`；`messages` 遵循 `{"role": "system" \| "user" \| "assistant", "content": str}` 约定，`output_schema` 为 JSON Schema |
| `TokenCounter.count` | `text: str` | `int` | 可选同步纯函数（`>= 0`、`count("") == 0`）；默认内置零依赖 CJK 感知估算器，将 7 个 CJK/全角闭区间 `U+3000..U+303F`、`U+3040..U+309F`、`U+30A0..U+30FF`、`U+3400..U+4DBF`、`U+4E00..U+9FFF`、`U+AC00..U+D7AF`、`U+FF00..U+FFEF` 按 `1.5` 计、其余按 `0.25` 计向上取整 |
| `Clock.now` | 无 | `datetime` | 可选同步时钟，返回带时区 UTC 时间；默认内置进程内单调非减 UTC 时钟 |

`GraphStore` 与 `ExternalKnowledgeSource` 作为后续提案的预留槽位，不在本提案实现范围内。

### 6. 在线 `RecallPayload` 与主动工具边界契约

- **`RecallPayload`：**
  - `hits: list[SearchHit]` — 确定性排序并受预算约束的召回命中。
  - `context: str` — 宿主无关的临时通道文本块，绝不改动静态系统提示词前缀，且不渲染内部 `score_breakdown`；当 `hits` 为空且 `abstention_hint is None` 时必为空字符串 `""`；当 `abstention_hint` 非空且 `hits` 为空时仅输出边界外的受信任 `abstention_hint`。
  - `abstention_hint: str | None` 与只读派生字段 `abstained: bool` — `abstained` 等价于 `abstention_hint is not None`。
  - `source_fallback_used: bool` — 只读派生字段，等价于 `hits` 是否含 `record_type == "source"`。
  - `trace_id: str` — UUIDv7 关联标识。
- **提示词注入隔离红线：**
  1. `RecallPayload.context` 与面向 LLM 的工具输出必须使用显式不可信数据边界声明，将每条召回内容与证据包裹在独立转义标签内，并对正文执行 `&`/`<`/`>` 转义及控制/BiDi 字符清洗。
  2. 受信任的 `abstention_hint` 始终渲染在不可信数据边界之外。
  3. 面向 LLM 的归因元数据对 `origin_sender_ids` 执行 `%XX` 编码防属性逃逸；`memory_read_evidence` 禁止透传 `SourceEvent.metadata`，并施加单条与总长度上限。
  - *非冻结参考约定：* 具体 XML 标签与属性命名、`token_budget` 整条跳过策略及工具默认 `limit` 不作为冻结 ABI，由编排层按 `eval/` 离线评测迭代优化，例如 `<memory_item ref="..." scope="..." senders="..." tier="...">`。
- **在线与主动工具隔离红线：**
  - 宿主带外绑定的 `ctx: IMAccessContext` 与可选 `trigger_source_id` **严禁暴露给 LLM Tool Schema**。
  - 特权管理原语（`system` 维护、`restore_artifact`、`purge_scopes`、`prune_unreferenced_sources`）严禁暴露给 LLM。
  - 宿主带外绑定非法抛 `ValidationError`，LLM 传错参数返回结构化错误；4 个主动工具（`memory_search`、`memory_read_evidence`、`memory_remember`、`memory_retire`）的完整编排与 Schema 细则由上层引擎编排层定义。

### 7. Fail-Closed 红线与受控降级

- **严格 Fail-Closed：** `ScopePolicy` 解析或鉴权异常立即拒绝，绝不放宽 `ScopeFilter`；写与变更路径 `count_recent_writes`、`commit_artifacts`、`retire_artifact`、`restore_artifact`、`purge_scopes` 及在线读路径 `recall`、`memory_search`、`memory_read_evidence` 遇 `StorageError` 立即中止/回滚并向上抛出，绝不跳过限流、谎报成功或返回未鉴权/未清洗文本。
- **受控降级：** 外部 `EmbeddingClient` 不可用、超时或返回非法/不匹配向量时，读路径降级词法加原文兜底，写路径以 `embedding=None` 提交保留词法能力；自定义 `TokenCounter.count` 抛异常或违约时降级内置 CJK 估算器。

### 8. 可观测性红线与协议原料

- **文本正文隐私红线：** 任何遥测轨迹、Token 成本账本与安全审计记录**严禁落盘原始对话文本、用户 `query`、`title`、`summary`、`detail` 及 `RecallPayload.context`**。
- **成本计量与协议原料：** 引擎发起的每次 LLM / Embedding 调用必须计量，优先采用真实 `TokenUsage`，缺失时降级使用 `TokenCounter` 估算。本提案向上游暴露 `RecallPayload.trace_id`、`SearchResponse` 的 `total_candidates` / `capped_hits` / `latencies_ms`、`SearchHit.score_breakdown` 以及 `EmbeddingResponse` / `StructuredLLMResponse` 的 `model_id` / `usage`。

## 缺点与代价

- **链式演进的祖先追溯开销：** 扁平不可变 `Artifact` 与单事务链式替代省去了双表版本复杂度，但查询多步替代历史需逐跳读取；IM 单条事实演进通常仅数跳，开销可控。
- **群内写入与变更门槛更严格：** 禁止普通 `member` 及任何角色在 `:user:` 写入 `constraint`，共享群 `member` 仅可变更自身唯一来源的 `fact`，非正式约定在群管确认前以 `episodic` 事实保存。
- **不维护跨回合 `purge_epoch` 围栏的极小竞态窗口：** 放弃在全链路和宿主协议中透传 `purge_epoch` 显著简化了接口与插件集成；有源写入仍由单写队列与 `source_id` 存在性校验防复活，仅在物理清群恰好穿插于无触发源的主动工具回合内时存在极低概率窗口。
- **双份存储开销：** 同时保留不可变 `SourceEvent` 与派生 `Artifact` 会增加一定本地磁盘占用，通过 `prune_unreferenced_sources` 缓解。

## 理由与备选方案

- **仅靠 Prompt 约束隐私——否决：** ConfAIde 与 PrivacyLens 等研究已证明提示词无法阻止跨上下文泄密；隐私边界必须在 `ScopePolicy` 与存储查询层硬执行。
- **双层 `Artifact` / `ArtifactRevision` 版本模型——否决：** 扁平不可变节点加单事务链式替代在双时态更新、跨权纠正与 N→1 合并上更统一简洁。
- **伪伴生源与单事务配额淘汰——推迟/否决：** 为凑齐外键向原始来源存储写入非聊天伪原文会污染原文索引与约束模型；将复杂单人独源配额淘汰塞入核心写事务成本过高，本提案采用写前频控与检索前 `max_per_sender` 即可应对。
- **纯父派生与持久化退避分页队列——推迟：** 本提案不做离线巩固，单机后台抽取器使用内存有界退避即可；待后续消融验证需要后再通过前向 Schema 迁移演进。

## 先例与参考

- **统一记忆分类框架（Forms–Functions–Dynamics）：** [Memory in the Age of AI Agents (arXiv:2512.13564)](https://arxiv.org/abs/2512.13564)
- **Agent 上下文隐私泄漏研究：** [ConfAIde (arXiv:2310.17884)](https://arxiv.org/abs/2310.17884)、[PrivacyLens (arXiv:2409.00138)](https://arxiv.org/abs/2409.00138)
- **记忆投毒与来源洗白攻击：** [MINJA (arXiv:2503.03704)](https://arxiv.org/abs/2503.03704)、[MemoryGraft (arXiv:2512.16962)](https://arxiv.org/abs/2512.16962)、[AgentPoison (arXiv:2407.12784)](https://arxiv.org/abs/2407.12784)
- **双时态记忆建模：** [Zep / Graphiti (arXiv:2501.13956)](https://arxiv.org/abs/2501.13956)
- **知识更新、显式拒答与记忆衰减：** [LongMemEval (arXiv:2410.10813)](https://arxiv.org/abs/2410.10813)、[MemoryBank (arXiv:2305.10250)](https://arxiv.org/abs/2305.10250)
- **认知约束与行为一致性评测：** [LoCoMo-Plus (arXiv:2602.10715)](https://arxiv.org/abs/2602.10715)
- **记忆税与原文兜底实证：** [Memory Tax (arXiv:2610.34073)](https://arxiv.org/abs/2610.34073)、[arXiv:2610.29823](https://arxiv.org/abs/2610.29823)
- **Source / Artifact / Lineage 分层治理参考：** [OceanBase PowerContext](https://github.com/oceanbase/powercontext)

## 未决问题

- **防灌水与衰减参数标定：** 速率限流窗口与次数、单回合工具调用上限、初始 `strength`、`strength_delta`、`max_strength`、衰减参数及 `max_per_sender` 上限将在离线评测中实证标定。
- **拒答校准阈值：** 触发 `abstained == True` 的具体分数门槛将在离线评测数据集上标定。

## 未来扩展

- 通过离线 A/B 消融验证后接入可插拔 `GraphStore`、`ExternalKnowledgeSource` 与基于原始 `SourceEvent` 重锚定的离线巩固机制。
- 在不改动存储与检索层的前提下，基于 `ScopePolicy[Ctx]` 为非 IM 多 Agent 场景新增独立策略实现。
