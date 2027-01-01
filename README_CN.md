<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme-hero-zh-dark.gif" />
    <img src="docs/assets/readme-hero-zh-light.gif" width="100%" alt="LociMem 48 项 IM 共享场景真实模型 A/B 实测：零泄密、零投毒，首位召回命中率 83.8% 对比直接搜原文 67.6%（提升 +16.2%），事实更新准确率 90.9%（原文 0%），0 私聊跨界泄漏，本地召回中位耗时 2.75 ms。" />
  </picture>
</p>

<h3 align="center">面向 IM 群聊与私聊场景的嵌入式长期记忆引擎</h3>

<p align="center">
  记得准、不串人、不泄密、单文件运行。
</p>

<p align="center">
  <a href="README.md">English</a> · <a href="README_CN.md">中文</a>
</p>

## LociMem 是什么

**LociMem 是面向 IM 群聊与私聊场景的开源嵌入式长期记忆引擎。** 它把碎片化的聊天对话整理成按空间隔离、可检索、可更新、可追溯的长期记忆，在需要时以结构化上下文交给对话机器人或 Agent：

- **清晰的隐私与写权限边界：** 将人设、群公共、群内个人与私聊记忆划分为四个独立 Scope；私聊记忆永不召回至任何群聊，来源绑定写权限阻止普通群聊消息污染共享群规或人设记忆。
- **准确的多说话人归因：** 群内个人记忆绑定不可变的 `sender_id` 而非易变群昵称，多人穿插对话也能准确区分「谁说过什么」。
- **事实更新可追溯、原文可兜底：** 信息变化时自动使旧事实失效并保留完整溯源链，同时支持原文 FTS5 回退检索，避免摘要丢失细节。
- **水群降噪与缓存友好：** 自动过滤极短水话且不漏掉关键事实；召回内容以 XML 边界封装供临时注入，不改动稳定系统提示词前缀。
- **单文件零扩展默认运行：** 元数据、零词典 CJK/ASCII FTS5 全文检索与 SQL 前过滤 NumPy 精确余弦检索统一存入单个 SQLite 文件并同事务读写，无需外部数据库或原生 C 扩展。
- **零原文可观测：** 记录每次召回的耗时、依据、打分拆解与模型/向量 Token 账本，绝不落盘原始聊天或查询正文。

可直接嵌入你的 IM 机器人或 Agent 应用，无需部署外部数据库服务。

## 快速开始

需要 **Python 3.12+**。LociMem 当前处于 `0.1.0.dev0`（暂未发布 PyPI），可直接通过 GitHub 地址安装，零原生 C 扩展依赖：

```bash
uv add "git+https://github.com/ctxloop/locimem.git"
# 或：pip install "git+https://github.com/ctxloop/locimem.git"
```

打开单文件 `SQLiteMemoryStore`，写入群聊消息，通过 `execute_tool` 保存隔离记忆，并调用 `recall` 获取带 XML 边界的召回上下文：

```python
import asyncio
from locimem import IMAccessContext, IMScopePolicy, LociMemEngine, TrustTier
from locimem.storage import SQLiteMemoryStore


async def main() -> None:
    async with SQLiteMemoryStore("locimem.db") as store:
        engine = LociMemEngine(store, policy=IMScopePolicy())
        ctx = IMAccessContext(
            channel_kind="group",
            platform="im",
            group_id="dev_group",
            sender_id="u_alice",
            sender_trust_tier=TrustTier.member,
        )

        source = await engine.ingest_source(
            ctx,
            role="user",
            content="I prefer dark mode and concise diffs during code reviews.",
            sender_name_snapshot="Alice",
        )

        saved = await engine.execute_tool(
            ctx,
            "memory_remember",
            {
                "visibility": "self",
                "kind": "fact",
                "title": "Code review preferences",
                "summary": "Prefers dark mode and concise diffs during code reviews.",
            },
            trigger_source_id=source.source_id,
        )
        print("Saved:", saved.ok, saved.data["ref"])

        payload = await engine.recall(ctx, "code review preferences")
        print(payload.context)


asyncio.run(main())
```

如需后台抽取与混合向量检索，向 `LociMemEngine` 注入异步 `LLMClient` 与可选 `EmbeddingClient`（可用 `pack_embedding_vector` 打包浮点向量），将 `engine.tool_definitions()` 配合每回合 `TurnToolState()` 暴露给模型，并按需调度 `await engine.run_extraction_batch()`。

## 隐私隔离与协议边界

所有表、索引与查询均显式携带 `tenant_id` 与规范 `scope_id`：

| Scope | 归属、可见范围与写权限 |
| :--- | :--- |
| `persona:{persona_id}` | 机器人人设记忆（仅 `system` 可写），同人设会话只读共享 |
| `group:{platform}:{group_id}` | 群公共梗、群规与集体约定，仅当前群可见（`member` 可写 `fact`，`scope_admin` 可写 `constraint`） |
| `group:{platform}:{group_id}:user:{sender_id}` | 成员在群内公开的偏好与事件，按不可变 `sender_id` 归因（仅 `fact`） |
| `dm:{platform}:{sender_id}` | 私聊专属记忆，**永不召回至任何群聊** |

存储（`MemoryStore`）、检索（`SearchIndex`）、作用域策略（`ScopePolicy`）、可观测钩子（`EngineObserver`）及模型/运行时提供方（`LLMClient`、`EmbeddingClient`、`TokenCounter`、`Clock`）均通过清晰、粗粒度的协议解耦，可按需替换底层后端与模型提供方，无需重写上层业务逻辑。
