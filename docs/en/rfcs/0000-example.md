English · [中文](../../zh/rfcs/0000-example.md)

# RFC 0000: Proposal Template

- **Proposal Name**: `short_unique_identifier`
- **Start Date**: `YYYY-MM-DD`
- **Status**: `Draft` (`Draft` | `In Review` | `Accepted` | `Rejected`)
- **RFC PR**: *(link to PR once opened)*
- **Tracking Issue**: *(optional)*

## Summary

One paragraph explaining the proposal and its core outcome.

## Motivation

Why are we making this change? What concrete IM group-chat or direct-message use cases does it serve, and what measurable improvement do we expect?

## Guide-level Explanation

Explain the proposal as if it were already part of LociMem and you were teaching it to users or contributors:

- Introduce any new concepts or terminology.
- Explain behavior primarily through concrete examples.
- Describe configuration, migration notes, warnings, or error messages where applicable.
- Call out behavioral differences for existing users.

## Reference-level Explanation

Provide enough technical detail that someone other than the author can implement and verify the design:

- Interactions with existing subsystems and public APIs.
- Storage protocol (`MemoryStore`, `SearchIndex`, `GraphStore`, `ExternalKnowledgeSource`) and SQLite Schema ABI impacts.
- Multi-tenant, four-quadrant privacy, and origin-bound write-authority guarantees (especially DM-to-group zero leakage and poisoning resistance).
- Edge cases, concurrency / CAS conflict behavior, and failure handling.
- Observability (recall trace fields, token accounting) and offline evaluation plan (`eval/` metrics and A/B comparison against both current and raw-source baselines).

## Drawbacks

Why should we **not** do this? Be explicit about complexity, maintenance burden, latency, and token cost.

## Rationale and Alternatives

- Why is this design better than the alternatives?
- What other designs were considered, and why were they rejected?
- What is the impact of not making this change?

## Prior Art

Discuss related work in LociMem, research papers, or open-source projects (using public URLs only). If none applies, state so explicitly.

## Unresolved Questions

- Which design questions must be resolved before this RFC is accepted?
- What related topics are intentionally out of scope?
- What follow-up decisions should be split into separate RFCs or ADRs?

## Future Possibilities

Natural follow-ups or extensions that provide useful context but are not required to accept this RFC.
