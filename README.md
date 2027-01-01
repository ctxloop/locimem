<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme-hero-en-dark.gif" />
    <img src="docs/assets/readme-hero-en-light.gif" width="100%" alt="LociMem live A/B benchmark on 48 shared IM cases on single-file SQLite: Zero leaks, zero poisoning, +16.2% higher Top-1 recall (83.8% vs 67.6% raw search baseline), 90.9% fact update accuracy (vs 0%), 0 DM-to-group privacy leaks, and 2.75 ms median local recall latency." />
  </picture>
</p>

<h3 align="center">Embedded long-term memory engine for IM group chats and direct messages</h3>

<p align="center">
  Accurate recall. Clear speaker boundaries. Strict privacy isolation. Single-file SQLite.
</p>

<p align="center">
  <a href="README.md">English</a> · <a href="README_CN.md">中文</a>
</p>

## What is LociMem

**LociMem is an open-source, embedded long-term memory engine for IM group chats and direct messages.** It turns fragmented conversations into scoped, searchable, updatable, and traceable long-term memory, and delivers structured context to your bot or agent when needed:

- **Strict privacy & write-authority boundaries:** Isolates persona, group-shared, group-member, and direct-message memory into four scopes; DM memory is never recalled into any group chat, and origin-bound write authority blocks untrusted messages from poisoning shared rules or persona memory.
- **Accurate speaker attribution:** Keys group-member memories by immutable `sender_id` instead of mutable group nicknames, keeping speakers distinct across interleaved multi-user threads.
- **Traceable updates & raw-source fallback:** Automatically supersedes outdated facts with full provenance timelines and falls back to raw-source FTS5 search so summary distillation never drops critical details.
- **Noise filtering & cache friendliness:** Filters ultra-short group chatter without dropping answer-bearing turns, and returns XML-wrapped context for temporary injection without mutating stable system prompt prefixes.
- **Single-file, zero-extension default:** Stores metadata, deterministic CJK/ASCII FTS5 search, and SQL-prefiltered NumPy exact cosine search in one SQLite file with ACID transactions—no external database or native C extension required.
- **Zero-text observability:** Emits structured recall latency, evidence, score breakdowns, and LLM/embedding token ledgers without persisting raw chat or query text.

Embed LociMem directly into your IM bot or agent application with zero external database services.

## Quickstart

Requires **Python 3.12+**. LociMem is currently in `0.1.0.dev0` (pre-PyPI); install directly from GitHub with zero native C extensions:

```bash
uv add "git+https://github.com/ctxloop/locimem.git"
# or: pip install "git+https://github.com/ctxloop/locimem.git"
```

Open a single-file `SQLiteMemoryStore`, ingest a group message, save a scoped memory via `execute_tool`, and recall XML-wrapped context:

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

For background extraction and hybrid vector search, inject async `LLMClient` and optional `EmbeddingClient` (pack float vectors with `pack_embedding_vector`) into `LociMemEngine`, expose `engine.tool_definitions()` with a per-turn `TurnToolState()` to your LLM loop, and schedule `await engine.run_extraction_batch()`.

## Scope Isolation and Protocols

Every table, index, and query explicitly carries `tenant_id` and canonical `scope_id`:

| Scope | Visibility & Write Authority |
| :--- | :--- |
| `persona:{persona_id}` | Bot persona memory (`system` write only), shared read-only across sessions using the same persona |
| `group:{platform}:{group_id}` | Group norms, jokes, and agreements visible only within that group (`member` writes `fact`, `scope_admin` writes `constraint`) |
| `group:{platform}:{group_id}:user:{sender_id}` | Member's public preferences and events inside a group, keyed by immutable `sender_id` (`fact` only) |
| `dm:{platform}:{sender_id}` | Direct-message memory, **never recalled into any group chat** |

Storage (`MemoryStore`), search (`SearchIndex`), scope policy (`ScopePolicy`), observability (`EngineObserver`), and model/runtime providers (`LLMClient`, `EmbeddingClient`, `TokenCounter`, `Clock`) sit behind narrow, coarse-grained protocols so backends and providers can be swapped without rewriting application logic.
