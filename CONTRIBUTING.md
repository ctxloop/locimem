# Contributing to LociMem

Thank you for your interest in contributing to **LociMem**. Before opening a pull request, read [AGENTS.md](AGENTS.md), [REVIEW.md](REVIEW.md), and [SECURITY.md](SECURITY.md).

## Development Setup

Requires **Python 3.12+** and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
```

## Required Local Checks

Run the full offline verification suite before submitting a PR:

```bash
uv run ruff check src tests eval
uv run ruff format --check src tests eval
uv run basedpyright src tests eval
uv run pytest
uv run python -m eval --datasets eval/datasets --output-dir /tmp/locimem-eval
uv run python -m eval --datasets eval/datasets --lexical-only --output-dir /tmp/locimem-eval-lex
```

## Contribution Rules

- **Preserve architectural invariants:** Keep `src/locimem/` free of chat-framework or IM SDK dependencies, maintain the cross-language SQLite Schema ABI, enforce multi-tenant four-quadrant scope isolation, and keep traces/cost ledgers zero-text.
- **License headers:** Every new source file covered by [.licenserc.yaml](.licenserc.yaml) must include the `Copyright The LociMem Authors.` and `SPDX-License-Identifier: Apache-2.0` header.
- **Bilingual documentation:** Keep [README.md](README.md) ↔ [README_CN.md](README_CN.md), `docs/en/` ↔ `docs/zh/`, and [SECURITY.md](SECURITY.md) synchronized whenever public APIs, schema ABI, or security boundaries change.
- **Empirical A/B evidence:** Changes to retrieval scoring, extraction/consolidation prompts, or salience/abstention behavior require apples-to-apples A/B benchmark evidence in `eval/` against both the current baseline and `raw_source_baseline`, passing all security gates (`G1–G5`).
- **Commit hygiene:** Keep commits focused and self-contained using concise Angular-style subjects (`feat:`, `fix:`, `docs:`, `refactor:`, `perf:`, `test:`, `build:`, `ci:`, `chore:`). Never commit secrets, `.env` files, local databases, or private chat data.

## License

By contributing to LociMem, you agree that your contributions will be licensed under the [Apache-2.0 License](LICENSE).
