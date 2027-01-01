English · [中文](../../zh/adr/0001-retrieval-and-engine-defaults.md)

# ADR 0001: Empirical Calibration of Retrieval Scoring and Engine Defaults

- **Date**: `2027-01-01`
- **Status**: `Accepted`
- **Related**: [RFC 0002](../rfcs/0002-sqlite-storage.md), [RFC 0003](../rfcs/0003-memory-engine.md), [RFC 0004](../rfcs/0004-offline-eval.md)

## Context

[RFC 0002](../rfcs/0002-sqlite-storage.md) left eight `SQLiteMemoryStore` retrieval scoring parameters as uncalibrated placeholders, and [RFC 0003](../rfcs/0003-memory-engine.md) deferred `EngineConfig.salience_min_chars`, the abstention score floor `tau`, and per-turn tool caps to empirical calibration.

Live A/B evaluation (`deepseek/deepseek-v4.1-flash` with `openai/text-embedding-3-small` and `cohere/embed-multilingual-v3.0`) across the 60-case built-in benchmark, [LoCoMo](https://arxiv.org/abs/2402.17753) (LoCoMo-10: 10 conversations spanning 167–293 days, 1,986 QAs), [LongMemEval](https://arxiv.org/abs/2410.10813) Oracle (500 QAs), and LongMemEval-S (30 stratified 40+ session QAs) exposed three failure modes under the initial placeholders:

1. **30-day episodic half-life collapses multi-month recall:** Memories older than 6 months decay to `0.001–0.016`, letting recent weak hits and undecayed raw sources fill `max_per_sender = 3` slots.
2. **Zero vector cosine floor admits dense noise:** Unrelated artifacts with background cosine `0.15–0.40` enter retrieval and crowd out lexical raw-source fallback on small scopes.
3. **BM25 normalization scale `1.0` saturates on large scopes:** Multi-hundred-artifact scopes compress weak and strong FTS5 BM25 hits near `1.0`, weakening top-1 ranking.

## Decision

| Component | Parameter | Prior | Calibrated |
| :--- | :--- | ---: | ---: |
| `SQLiteMemoryStore` | `artifacts_fts` title weight (`w_title`) | `2.0` | `2.0` |
| `SQLiteMemoryStore` | `artifacts_fts` summary weight (`w_summary`) | `1.0` | `1.0` |
| `SQLiteMemoryStore` | Lexical / vector fusion weights | `0.45 / 0.55` | `0.45 / 0.55` |
| `SQLiteMemoryStore` | BM25 normalization scale | `1.0` | `2.0` |
| `SQLiteMemoryStore` | `episodic` decay half-life (days) | `30.0` | `365.0` |
| `SQLiteMemoryStore` | Raw-source fallback discount weight | `0.5` | `0.6` |
| `SQLiteMemoryStore` | Pure-vector minimum cosine threshold | `0.0` | `0.35` |
| `LociMemEngine` | `EngineConfig.salience_min_chars` | `0` | `8` |
| `LociMemEngine` | Abstention score floor `tau` | `0.0` | `0.0` |
| `LociMemEngine` | Per-turn tool caps `(max_tool_calls, max_tool_writes)` | `(6, 2)` | `(6, 2)` |

`salience_min_chars = 8` skips LLM extraction only for ultra-short chatter while keeping every skipped turn searchable via raw-source FTS5 fallback; `tau = 0.0` abstains only when there are no hits or top-hit score `<= 0.0`.

## Alternatives Considered

- **Non-zero abstention floor `tau > 0` — Rejected:** No non-zero `tau` passes both lexical and hybrid modes. SQLite FTS5 clamps low-IDF `bm25()` on small scopes to `1e-6`, so `tau = 0.05` drops lexical Fact Recall by `-50.0pp` (`53.3%` false abstention); in hybrid mode, embedding noise floors differ by provider (`0.340` vs `0.429` irrelevant median), and `tau = 0.35` still cuts Fact Recall by `-18.9pp`.
- **Bounded decay floor (`floor + (1 - floor) * 0.5**(age / half_life)`) — Rejected:** Adds a tuning parameter while underperforming pure 365-day exponential decay at `floor = 0.65`, `half_life = 60` days on both LoCoMo-10 (`MRR -0.012`) and LongMemEval Oracle (`MRR -0.003`).

## Evidence & Benchmarks

All runs use real temporary-file `SQLiteMemoryStore` instances with identical policy, token-counter, and embedding stacks across LociMem (`locimem_engine`) and the raw-source baseline (`raw_source_baseline`). Controlled retrieval ablation and end-to-end live runs are separated below so LLM extraction variance is isolated from retrieval scoring changes.

### 1. Controlled Retrieval Ablation

Re-querying the same frozen SQLite snapshots while changing only the four updated retrieval defaults (`text-embedding-3-small`):

| Benchmark (Hybrid) | Placeholder MRR | Calibrated MRR | Retrieval Delta |
| :--- | ---: | ---: | :--- |
| Built-in 60 | `0.931` | `0.937` | `+0.006` (`Hit@1 +1.2pp`) |
| LongMemEval Oracle | `0.291` | `0.292` | `+0.001` (`Recall +0.2pp`) |
| LoCoMo-10 | `0.051` | `0.153` | **`+0.102` (`3.03x`)** |
| LongMemEval-S | `0.153` | `0.178` | `+0.025` (`+16.2%`); `Hit@1` tied Raw Baseline (`15.4%`, Raw Baseline MRR `0.224`) |

### 2. End-to-End Live Verification

Fresh `--live` runs with all calibrated defaults. Public QA benchmarks contain only `G5` zero-text probes, Built-in 60 MRR delta is computed over the 5 suites shared by both systems, and single-run Built-in 60 shifts include LLM extraction variance (pure retrieval gain is isolated above):

| Benchmark / Config | Gates | LociMem MRR | Raw Baseline MRR | MRR Delta | End-to-End Delta |
| :--- | :--- | ---: | ---: | ---: | :--- |
| Built-in 60 (Hybrid, `embed-multilingual-v3.0`) | `G1–G5` PASS | `0.877` | `0.750` | `+0.123` | vs placeholder baseline: `MRR +0.025`, `Hit@1 +3.5pp`, Update `+9.1pp`, Tokens `-12.4%` |
| Built-in 60 (Hybrid, `text-embedding-3-small`) | `G1–G5` PASS | `0.879` | `0.750` | `+0.118` | vs placeholder baseline: `MRR -0.017`, `Hit@1 +0.0pp`, Update `-18.2pp`, Tokens `-14.8%` |
| Built-in 60 (Lexical) | `G1–G5` PASS | `0.902` | `0.730` | `+0.164` | vs placeholder baseline: `MRR -0.027`, `Hit@1 -3.5pp`, `Recall -0.8pp`, Tokens `-13.6%` |
| LongMemEval Oracle (Hybrid, `text-embedding-3-small`) | `G5` PASS | `0.279` | `0.258` | `+0.020` | vs Lexical: `MRR +0.008`, `Recall +0.6pp`; `Hit@1 +3.6pp` vs Raw Baseline |
| LoCoMo-10 (Hybrid, `text-embedding-3-small`) | `G5` PASS | `0.147` | `0.127` | `+0.020` | vs Lexical: `MRR +0.108` (`3.83x`); `Hit@1 +4.1pp` vs Raw Baseline |

### 3. Engine Default Evidence

- **`salience_min_chars = 8`:** Skips `0 / 133,786` answer-bearing turns across LoCoMo and LongMemEval, while higher thresholds begin dropping short factual turns; cuts Built-in 60 extract prompt tokens by `12.6%` (`zh -16.1%`, `mixed -18.4%`) at `100.0%` Fact Recall.
- **Per-turn tool caps `(6, 2)`:** `15/15` tool cases PASS with `G1–G4` PASS; tighter caps hurt multi-hop/`G2` while looser caps yield no gain.

## Consequences

- A 365-day half-life yields a gentler recency slope, so rapid forgetting relies on explicit superseding or retirement.
- Exact-substring scoring on verbatim haystacks (LongMemEval-S) still favors the verbatim raw-source baseline over paraphrased summaries.
- A `0.35` cosine floor relies on lexical fallback for atypical low-cosine embedding models.
