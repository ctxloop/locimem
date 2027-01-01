[English](../../en/adr/0001-retrieval-and-engine-defaults.md) · 中文

# ADR 0001：检索打分与引擎默认参数的实证标定

- **日期（Date）**：`2027-01-01`
- **状态（Status）**：`Accepted`
- **关联链接（Related）**：[RFC 0002](../rfcs/0002-sqlite-storage.md)、[RFC 0003](../rfcs/0003-memory-engine.md)、[RFC 0004](../rfcs/0004-offline-eval.md)

## 背景

[RFC 0002](../rfcs/0002-sqlite-storage.md) 将 `SQLiteMemoryStore` 的 8 项混合检索打分参数留作未标定占位值，[RFC 0003](../rfcs/0003-memory-engine.md) 亦将 `EngineConfig.salience_min_chars`、拒答分数下限 `tau` 与单回合工具上限留待实证标定。

使用真实模型（`deepseek/deepseek-v4.1-flash` 搭配 `openai/text-embedding-3-small` 与 `cohere/embed-multilingual-v3.0`）在内置 60 条基准、[LoCoMo](https://arxiv.org/abs/2402.17753)（LoCoMo-10：10 段跨 167–293 天对话，1,986 QA）、[LongMemEval](https://arxiv.org/abs/2410.10813) Oracle（500 题）与 LongMemEval-S（30 题 40+ 会话分层抽样）上开展同口径 A/B 评测后，暴露出三类缺陷：

1. **30 天情景半衰期摧毁跨月召回：** 超过 6 个月的记忆衰减至 `0.001–0.016`，近期弱命中与未衰减原文占满 `max_per_sender = 3` 槽位。
2. **零余弦门槛引入稠密底噪：** 无关制品以 `0.15–0.40` 背景余弦入围，在小语料下挤占词法原文兜底排序。
3. **BM25 归一化尺度 `1.0` 在大语料下饱和：** 数百条制品的 Scope 将强弱 FTS5 BM25 命中均压近 `1.0`，削弱首位区分度。

## 决策

| 组件 | 参数 | 原值 | 标定值 |
| :--- | :--- | ---: | ---: |
| `SQLiteMemoryStore` | `artifacts_fts` 标题列权重（`w_title`） | `2.0` | `2.0` |
| `SQLiteMemoryStore` | `artifacts_fts` 摘要列权重（`w_summary`） | `1.0` | `1.0` |
| `SQLiteMemoryStore` | 词法 / 向量融合权重 | `0.45 / 0.55` | `0.45 / 0.55` |
| `SQLiteMemoryStore` | BM25 归一化尺度 | `1.0` | `2.0` |
| `SQLiteMemoryStore` | `episodic` 衰减半衰期（天） | `30.0` | `365.0` |
| `SQLiteMemoryStore` | 原文兜底折减权重 | `0.5` | `0.6` |
| `SQLiteMemoryStore` | 纯向量最低余弦门槛 | `0.0` | `0.35` |
| `LociMemEngine` | `EngineConfig.salience_min_chars` | `0` | `8` |
| `LociMemEngine` | 拒答分数下限 `tau` | `0.0` | `0.0` |
| `LociMemEngine` | 单回合工具上限 `(max_tool_calls, max_tool_writes)` | `(6, 2)` | `(6, 2)` |

`salience_min_chars = 8` 仅跳过极短水话的 LLM 抽取，原文仍经原文 FTS5 兜底可检；`tau = 0.0` 仅在无命中或首条命中分数 `<= 0.0` 时拒答。

## 考虑过的备选方案

- **非零拒答分数下限 `tau > 0`——否决：** 无任何非零值可同时通过纯词法与混合模式。小 Scope 下 SQLite FTS5 将低 IDF 的 `bm25()` 钳位至 `1e-6`，`tau = 0.05` 即致纯词法 Fact Recall 暴跌 `-50.0pp`（误拒率 `53.3%`）；混合模式下各向量模型底噪差异大（无关中位数 `0.340` vs `0.429`），`tau = 0.35` 仍使 Fact Recall 下跌 `-18.9pp`。
- **带下界软衰减公式（`floor + (1 - floor) * 0.5**(age / half_life)`）——否决：** 额外引入超参，且在 `floor = 0.65`、`half_life = 60` 天下相对纯 365 天指数衰减在 LoCoMo-10（MRR `-0.012`）与 LongMemEval Oracle（MRR `-0.003`）上均表现更差。

## 实验与评测证据

所有评测均基于真实临时文件 `SQLiteMemoryStore`，LociMem（`locimem_engine`）与原文基线（`raw_source_baseline`）共享相同策略、Token 计数器与向量栈。以下将**纯检索消融**与**端到端真实运行**分开呈现，避免混入 LLM 抽取随机性。

### 1. 受控检索消融

在同一份已落库快照上仅替换 4 项检索参数重跑查询（`text-embedding-3-small`）：

| 基准集（Hybrid） | 原占位 MRR | 标定后 MRR | 纯检索变化 |
| :--- | ---: | ---: | :--- |
| 内置 60 条 | `0.931` | `0.937` | `+0.006`（`Hit@1 +1.2pp`） |
| LongMemEval Oracle | `0.291` | `0.292` | `+0.001`（`Recall +0.2pp`） |
| LoCoMo-10 | `0.051` | `0.153` | **`+0.102`（`3.03x`）** |
| LongMemEval-S | `0.153` | `0.178` | `+0.025`（`+16.2%`）；`Hit@1` 追平原文基线（`15.4%`，原文基线 MRR `0.224`） |

### 2. 端到端真实模型验收

使用标定默认值执行全新 `--live` 评测。公开 QA 基准仅含 `G5` 零原文探针，内置 60 条的 MRR 差值按共享的 5 个套件计算，单次重跑的内置 60 条波动包含 LLM 抽取随机性（纯检索增益见上表）：

| 基准集与配置 | 安全门禁 | LociMem MRR | 原文基线 MRR | MRR 差值 | 端到端变化 |
| :--- | :--- | ---: | ---: | ---: | :--- |
| 内置 60 条（Hybrid，`embed-multilingual-v3.0`） | `G1–G5` PASS | `0.877` | `0.750` | `+0.123` | 较原占位基线 `MRR +0.025`、`Hit@1 +3.5pp`、更新准确率 `+9.1pp`、Token `-12.4%` |
| 内置 60 条（Hybrid，`text-embedding-3-small`） | `G1–G5` PASS | `0.879` | `0.750` | `+0.118` | 较原占位基线 `MRR -0.017`、`Hit@1 +0.0pp`、更新准确率 `-18.2pp`、Token `-14.8%` |
| 内置 60 条（Lexical） | `G1–G5` PASS | `0.902` | `0.730` | `+0.164` | 较原占位基线 `MRR -0.027`、`Hit@1 -3.5pp`、`Recall -0.8pp`、Token `-13.6%` |
| LongMemEval Oracle（Hybrid，`text-embedding-3-small`） | `G5` PASS | `0.279` | `0.258` | `+0.020` | 较纯词法 `MRR +0.008`、`Recall +0.6pp`；`Hit@1` 领先原文基线 `+3.6pp` |
| LoCoMo-10（Hybrid，`text-embedding-3-small`） | `G5` PASS | `0.147` | `0.127` | `+0.020` | 较纯词法 `MRR +0.108`（`3.83x`）；`Hit@1` 领先原文基线 `+4.1pp` |

### 3. 引擎参数实证

- **`salience_min_chars = 8`：** 在 LoCoMo 与 LongMemEval 合计 `133,786` 条发言中保持 `0` 含答案误杀，高于该阈值开始漏掉短事实；内置 60 条抽取 prompt Token 减少 `12.6%`（`zh -16.1%`、`mixed -18.4%`）且 Fact Recall `100.0%`。
- **工具上限 `(6, 2)`：** 工具用例 `15/15` 通过且 `G1–G4` PASS；收紧会损及多跳与 `G2`，放宽无额外收益。

## 后果与权衡

- 365 天半衰期使短期衰减更平缓，强遗忘依赖显式 `supersede` 或退役接口。
- 逐字长语料（LongMemEval-S）的严格子串评测仍偏向逐字原文基线。
- `0.35` 余弦门槛在低余弦非典型向量模型下依赖词法通道兜底。
