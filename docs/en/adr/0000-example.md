English · [中文](../../zh/adr/0000-example.md)

# ADR 0000: Decision Template

- **Date**: `YYYY-MM-DD`
- **Status**: `Proposed` (`Proposed` | `Accepted` | `Rejected` | `Superseded by ADR-NNNN`)
- **Related**: *(optional public link to RFC, PR, issue, or paper)*

## Context

State the technical problem, concrete constraints, and key facts that force a decision. Keep all context and references public and self-contained.

## Decision

State the decision clearly and concisely in active voice. Specify any invariants, boundaries, or interfaces this decision establishes.

## Alternatives Considered

- **Option A**: Brief description and why it was not chosen.
- **Option B**: Brief description and why it was not chosen.

## Evidence & Benchmarks

*(Required when the decision involves retrieval scoring, memory algorithms, or storage trade-offs; write `N/A` if not applicable.)*

| Metric | Baseline | Candidate | Delta |
| :--- | :--- | :--- | :--- |
| Recall / Accuracy | | | |
| Delta vs Raw-Source Baseline | | | |
| Contradiction / Privacy / Poisoning | | | |
| Recall P95 Latency (ms) | | | |
| Injected Tokens / Turn | | | |
| Background Token Cost | | | |

## Consequences

- **Benefits**: Expected improvements and enabled capabilities.
- **Trade-offs & Costs**: Limitations, added complexity, or operational constraints.
- **Migration / Rollback**: Compatibility impact and how to revert or supersede if needed.
