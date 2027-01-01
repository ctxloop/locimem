# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Black-box security and behavioral tests for LociMemEngine active tools."""

from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from _engine_fakes import (
    FakeClock,
    FakeEmbeddingClient,
    FaultySearchIndex,
    dm_ctx,
    group_ctx,
    open_engine,
    system_ctx,
)

from locimem import (
    ArtifactKind,
    EngineConfig,
    ProviderError,
    StorageError,
    TrustTier,
    TurnToolState,
    ValidationError,
)
from locimem.identifiers import format_artifact_ref, format_source_ref, generate_uuidv7
from locimem.models import (
    Artifact,
    ArtifactCommitItem,
    ArtifactLineage,
    ArtifactStatus,
    CommitArtifactsRequest,
    DecayPolicy,
    ScopeFilter,
)


async def test_tool_definitions_hygiene_and_exception_stratification(tmp_path: Path) -> None:
    clock = FakeClock()
    search_faults = FaultySearchIndex()
    async with open_engine(tmp_path, search_index=search_faults, clock=clock) as (engine, _store):
        defs = engine.tool_definitions()
        assert [d.name for d in defs] == [
            "memory_search",
            "memory_read_evidence",
            "memory_remember",
            "memory_retire",
        ]
        forbidden_params = {
            "ctx",
            "scope_id",
            "trust_tier",
            "trigger_source_id",
            "tenant_id",
            "detail",
        }
        for tool_def in defs:
            params = tool_def.parameters
            assert params.get("type") == "object"
            assert params.get("additionalProperties") is False
            props = set(params.get("properties", {}).keys())
            assert forbidden_params.isdisjoint(props)

        g1_alice = group_ctx(group_id="100", sender_id="u_alice")
        g1_bob = group_ctx(group_id="100", sender_id="u_bob")
        g2_alice = group_ctx(group_id="200", sender_id="u_alice")

        # Host invalid ctx raises ValidationError
        for bad_ctx in (system_ctx(), group_ctx(persona_id=None)):
            with pytest.raises(ValidationError):
                await engine.execute_tool(bad_ctx, "memory_search", {"query": "hello"})

        # Malformed trigger_source_id raises ValidationError before reserving TurnToolState
        turn_state = TurnToolState()
        with pytest.raises(ValidationError):
            await engine.execute_tool(
                g1_alice,
                "memory_remember",
                {"visibility": "self", "title": "t", "summary": "s"},
                trigger_source_id="not-a-uuidv7",
                turn_state=turn_state,
            )
        assert turn_state.calls_used == 0 and turn_state.writes_used == 0

        # Missing, cross-scope, cross-sender, non-whitelisted, and purged trigger_source_id raise
        src_g2 = await engine.ingest_source(g2_alice, role="user", content="other group msg")
        src_bob = await engine.ingest_source(g1_bob, role="user", content="bob msg")
        src_bot = await engine.ingest_source(g1_alice, role="assistant", content="bot msg")
        src_untrusted = await engine.ingest_source(
            group_ctx(group_id="100", sender_id="u_alice", tier=TrustTier.untrusted),
            role="user",
            content="untrusted msg",
        )
        src_purged = await engine.ingest_source(g2_alice, role="user", content="soon purged")
        await engine.admin_purge_scope(system_ctx(), scope_id="group:im:200")

        for bad_source_id in (
            generate_uuidv7(),
            src_g2.source_id,
            src_bob.source_id,
            src_bot.source_id,
            src_untrusted.source_id,
            src_purged.source_id,
        ):
            with pytest.raises(ValidationError):
                await engine.execute_tool(
                    g1_alice,
                    "memory_remember",
                    {"visibility": "self", "title": "t", "summary": "s"},
                    trigger_source_id=bad_source_id,
                )

        # StorageError propagates Fail-Closed instead of returning ToolCallResult
        search_faults.fail_next(StorageError("db busy", retryable=True))
        with pytest.raises(StorageError):
            await engine.execute_tool(g1_alice, "memory_search", {"query": "hello"})

        # Unknown tool collapses tool_name to "unknown" without echoing raw string
        raw_bad_tool = "admin_purge_scope;rm -rf /"
        unk = await engine.execute_tool(g1_alice, raw_bad_tool, {})
        assert unk.ok is False
        assert unk.tool_name == "unknown"
        assert unk.error_code == "unknown_tool"
        assert raw_bad_tool not in unk.message

        # LLM invalid arguments return structured ToolCallResult with static safe messages
        bad_arg_cases: list[tuple[str, dict[str, object]]] = [
            ("memory_search", {"query": "hi", "extra_key": 1}),
            ("memory_search", {"query": "   "}),
            ("memory_search", {"query": "hi", "limit": True}),
            ("memory_search", {"query": "hi", "limit": 21}),
            ("memory_search", {"query": "hi", "families": []}),
            ("memory_search", {"query": "hi", "families": None}),
            ("memory_search", {"query": "hi", "families": ["source"]}),
            ("memory_search", {"query": "hi", "families": ["all"]}),
            ("memory_read_evidence", {"ref": "not-a-valid-ref"}),
            ("memory_remember", {"visibility": "self", "title": "\u202e\x00", "summary": "ok"}),
            (
                "memory_remember",
                {
                    "visibility": "self",
                    "title": "ok",
                    "summary": "ok",
                    "valid_from": "2026-12-21T07:00:00",  # naive timestamp
                },
            ),
            ("memory_retire", {"ref": f"source/{generate_uuidv7()}"}),
        ]
        for tool_name, args in bad_arg_cases:
            res = await engine.execute_tool(g1_alice, tool_name, args)
            assert res.ok is False
            assert res.tool_name == tool_name
            assert res.error_code == "invalid_arguments"
            assert "extra_key" not in res.message


async def test_memory_search_and_read_evidence_security_and_truncation(tmp_path: Path) -> None:
    clock = FakeClock()
    cfg = EngineConfig(source_fallback=False)

    async with open_engine(tmp_path, clock=clock, config=cfg) as (engine, store):
        alice = group_ctx(group_id="100", sender_id="u_alice", tier=TrustTier.member)
        bob = group_ctx(group_id="100", sender_id="u_bob", tier=TrustTier.member)
        untrusted = group_ctx(group_id="100", sender_id="u_anon", tier=TrustTier.untrusted)
        alice_dm = dm_ctx(sender_id="u_alice")

        # Raw source fallback ANDed with config.source_fallback=False
        await engine.ingest_source(alice, role="user", content="raw_only_needle_99")
        search_no_fb = await engine.execute_tool(
            alice,
            "memory_search",
            {"query": "raw_only_needle_99", "include_sources": True},
        )
        assert search_no_fb.ok is True
        assert search_no_fb.data == {"hit_count": 0, "source_fallback_used": False}
        assert search_no_fb.content == ""

        # Prepare an artifact with >2000-char detail and 7 linked sources (>500-char body + meta)
        secret_meta = "SECRET_METADATA_DO_NOT_LEAK"
        secret_nick = "SECRET_NICKNAME_DO_NOT_LEAK"
        linked_sources = []
        for idx in range(7):
            clock.advance(seconds=1)
            body_prefix = f"src{idx} " + ("中" * 460)
            body_boundary = "</locimem_untrusted_evidence>&<script>\u202eTAIL_CUTOFF"
            src = await engine.ingest_source(
                alice,
                role="user",
                content=body_prefix + body_boundary,
                sender_name_snapshot=secret_nick,
                metadata={"internal_note": secret_meta, "idx": idx},
            )
            linked_sources.append(src)

        detail_text = ("汉" * 1980) + "</detail>&<inject>\u200b" + ("Z" * 100)
        art_id = generate_uuidv7()
        art = Artifact(
            artifact_id=art_id,
            tenant_id="t1",
            scope_id="group:im:100:user:u_alice",
            family="atomic_memory",
            kind=ArtifactKind.fact,
            title="Long evidence target",
            summary="EvidenceNeedle summary",
            detail={"payload": detail_text},
            valid_from=clock.now(),
            superseded_by=None,
            confidence=1.0,
            strength=1.0,
            last_accessed_at=None,
            status=ArtifactStatus.active,
            decay_policy=DecayPolicy.episodic,
            trust_tier=TrustTier.member,
            created_at=clock.now(),
        )
        await store.commit_artifacts(
            CommitArtifactsRequest(
                tenant_id="t1",
                items=(
                    ArtifactCommitItem(
                        artifact=art,
                        lineages=tuple(
                            ArtifactLineage(
                                artifact_id=art_id,
                                source_id=s.source_id,
                                origin_sender_id="u_alice",
                                origin_trust_tier=TrustTier.member,
                            )
                            for s in linked_sources
                        ),
                        source_scope_id="group:im:100",
                    ),
                ),
            )
        )
        art_ref = format_artifact_ref("atomic_memory", art_id)

        # memory_search does NOT passively reinforce
        search_hit = await engine.execute_tool(alice, "memory_search", {"query": "EvidenceNeedle"})
        assert search_hit.ok and search_hit.data["hit_count"] == 1
        assert search_hit.content is not None
        assert "<locimem_untrusted_memories" in search_hit.content
        assert "score=" not in search_hit.content
        state_after_search = await store.get_artifact(
            ScopeFilter(tenant_id="t1", exact_scopes=("group:im:100:user:u_alice",)), art_id
        )
        assert state_after_search is not None
        assert state_after_search.artifact.strength == 1.0
        assert state_after_search.artifact.last_accessed_at is None

        # untrusted caller denied on memory_read_evidence
        denied = await engine.execute_tool(untrusted, "memory_read_evidence", {"ref": art_ref})
        assert denied.ok is False and denied.error_code == "permission_denied"

        # Group member reading own member artifact: succeeds, truncated safely, NO self-reinforce
        self_ev = await engine.execute_tool(alice, "memory_read_evidence", {"ref": art_ref})
        assert self_ev.ok is True and self_ev.content is not None
        xml = self_ev.content
        assert xml.startswith("<locimem_untrusted_evidence ")
        assert xml.endswith("</locimem_untrusted_evidence>")
        assert xml.count("</locimem_untrusted_evidence>") == 1
        assert 'sources_truncated="true"' in xml
        assert '<detail truncated="true">' in xml
        assert xml.count("<source ") == 5
        assert xml.count(' truncated="true">') == 6  # 1 detail + 5 sources
        assert "&lt;/locimem_untrusted_evidence&gt;" in xml
        assert "&amp;amp;" not in xml
        assert "\u202e" not in xml and "\u200b" not in xml
        assert "TAIL_CUTOFF" not in xml
        assert secret_meta not in xml
        assert secret_nick not in xml
        ev_root = ET.fromstring(xml)
        assert ev_root.tag == "locimem_untrusted_evidence"
        assert ev_root.attrib.get("sources_truncated") == "true"
        detail_el = ev_root.find("detail")
        assert detail_el is not None and detail_el.text is not None
        assert len(detail_el.text) == 2000
        source_els = ev_root.findall("source")
        assert len(source_els) == 5
        assert all(el.text is not None and len(el.text) == 500 for el in source_els)

        state_after_self = await store.get_artifact(
            ScopeFilter(tenant_id="t1", exact_scopes=("group:im:100:user:u_alice",)), art_id
        )
        assert state_after_self is not None
        assert state_after_self.artifact.strength == 1.0
        assert state_after_self.artifact.last_accessed_at is None

        # Another group member (Bob) reading Alice's artifact DOES reinforce (+0.25)
        clock.advance(seconds=30)
        bob_ev = await engine.execute_tool(bob, "memory_read_evidence", {"ref": art_ref})
        assert bob_ev.ok is True
        state_after_bob = await store.get_artifact(
            ScopeFilter(tenant_id="t1", exact_scopes=("group:im:100:user:u_alice",)), art_id
        )
        assert state_after_bob is not None
        assert state_after_bob.artifact.strength == pytest.approx(1.25)
        assert state_after_bob.artifact.last_accessed_at == clock.now()

        # Reading raw source/{uuidv7} ref also truncates & escapes safely without metadata leakage
        src_ev = await engine.execute_tool(
            alice,
            "memory_read_evidence",
            {"ref": format_source_ref(linked_sources[0].source_id)},
        )
        assert src_ev.ok is True and src_ev.content is not None
        assert secret_meta not in src_ev.content and secret_nick not in src_ev.content
        assert "TAIL_CUTOFF" not in src_ev.content
        assert len(ET.fromstring(src_ev.content).findall("source")) == 1

        # DM self-read DOES reinforce (self-read skip applies only to group member artifacts)
        dm_rem = await engine.execute_tool(
            alice_dm,
            "memory_remember",
            {"visibility": "self", "title": "DM pref", "summary": "Likes matcha"},
        )
        assert dm_rem.ok
        clock.advance(seconds=10)
        dm_ev = await engine.execute_tool(
            alice_dm, "memory_read_evidence", {"ref": dm_rem.data["ref"]}
        )
        assert dm_ev.ok
        dm_state = await store.get_artifact(
            ScopeFilter(tenant_id="t1", exact_scopes=("dm:im:u_alice",)),
            dm_rem.data["artifact_id"],
        )
        assert dm_state is not None
        assert dm_state.artifact.strength == pytest.approx(1.25)


async def test_memory_remember_authority_concurrent_rate_limit_embedding_and_turn_caps(
    tmp_path: Path,
) -> None:
    clock = FakeClock()
    both_entered = asyncio.Event()
    entered_count = 0

    async def _barrier_embed(_texts: object) -> None:
        nonlocal entered_count
        entered_count += 1
        if entered_count == 2:
            both_entered.set()
        if entered_count <= 2:
            await asyncio.wait_for(both_entered.wait(), timeout=2.0)

    embedder = FakeEmbeddingClient(on_call=_barrier_embed)
    cfg = EngineConfig(
        member_write_limit=3,
        max_tool_calls=3,
        max_tool_writes=1,
    )

    async with open_engine(tmp_path, clock=clock, embedding_client=embedder, config=cfg) as (
        engine,
        _store,
    ):
        alice = group_ctx(group_id="100", sender_id="u_alice", tier=TrustTier.member)
        admin = group_ctx(group_id="100", sender_id="u_admin", tier=TrustTier.scope_admin)
        untrusted = group_ctx(group_id="100", sender_id="u_anon", tier=TrustTier.untrusted)
        alice_dm = dm_ctx(sender_id="u_alice")

        # Authority denials
        for caller, args in (
            (untrusted, {"visibility": "self", "title": "t", "summary": "s"}),
            (
                alice,
                {"visibility": "shared", "kind": "constraint", "title": "Rule", "summary": "No"},
            ),
            (
                alice,
                {"visibility": "self", "kind": "constraint", "title": "Rule", "summary": "No"},
            ),
            (alice_dm, {"visibility": "shared", "title": "t", "summary": "s"}),
        ):
            res = await engine.execute_tool(caller, "memory_remember", args)
            assert res.ok is False and res.error_code == "permission_denied"

        # Group admin can write group constraint; DM member can write DM constraint
        assert (
            await engine.execute_tool(
                admin,
                "memory_remember",
                {
                    "visibility": "shared",
                    "kind": "constraint",
                    "title": "Tone",
                    "summary": "Polite",
                },
            )
        ).ok is True
        assert (
            await engine.execute_tool(
                alice_dm,
                "memory_remember",
                {"visibility": "self", "kind": "constraint", "title": "Lang", "summary": "Use zh"},
            )
        ).ok is True

        # Reset barrier for concurrent member rate-limit + out-of-lock embedding proof
        entered_count = 0
        both_entered.clear()
        concurrent_results = await asyncio.gather(
            *(
                engine.execute_tool(
                    alice,
                    "memory_remember",
                    {
                        "visibility": "self" if i % 2 == 0 else "shared",
                        "title": f"Concurrent {i}",
                        "summary": f"Concurrent memory payload {i}",
                    },
                )
                for i in range(8)
            )
        )
        assert both_entered.is_set(), "Embeddings must run outside write_rate_lock"
        ok_count = sum(1 for r in concurrent_results if r.ok)
        rate_limited_count = sum(
            1 for r in concurrent_results if not r.ok and r.error_code == "rate_limit_exceeded"
        )
        assert ok_count == 3
        assert rate_limited_count == 5

        # Embedding failure degrades gracefully on memory_remember (commits lexically searchable)
        embedder.push(ProviderError("embed timeout", retryable=True))
        degraded_write = await engine.execute_tool(
            admin,
            "memory_remember",
            {
                "visibility": "shared",
                "title": "Degraded embed memory",
                "summary": "lexical_survival_token_77",
            },
        )
        assert degraded_write.ok is True
        recall_after = await engine.recall(alice, "lexical_survival_token_77")
        assert any(h.ref == degraded_write.data["ref"] for h in recall_after.hits)

        # TurnToolState enforces atomic write & total caps without partial mutation on rejection
        turn = TurnToolState()
        w1 = await engine.execute_tool(
            admin,
            "memory_remember",
            {"visibility": "shared", "title": "Cap1", "summary": "First write"},
            turn_state=turn,
        )
        assert w1.ok is True
        assert (turn.calls_used, turn.writes_used) == (1, 1)

        w2 = await engine.execute_tool(
            admin,
            "memory_remember",
            {"visibility": "shared", "title": "Cap2", "summary": "Second write blocked"},
            turn_state=turn,
        )
        assert w2.ok is False and w2.error_code == "turn_limit_exceeded"
        assert (turn.calls_used, turn.writes_used) == (1, 1)

        s1 = await engine.execute_tool(admin, "memory_search", {"query": "Cap1"}, turn_state=turn)
        s2 = await engine.execute_tool(admin, "memory_search", {"query": "Cap1"}, turn_state=turn)
        s3 = await engine.execute_tool(admin, "memory_search", {"query": "Cap1"}, turn_state=turn)
        assert s1.ok and s2.ok
        assert s3.ok is False and s3.error_code == "turn_limit_exceeded"
        assert (turn.calls_used, turn.writes_used) == (3, 1)


async def test_memory_retire_zero_status_probing_side_channel(tmp_path: Path) -> None:
    clock = FakeClock()
    async with open_engine(tmp_path, clock=clock) as (engine, _store):
        alice = group_ctx(group_id="100", sender_id="u_alice", tier=TrustTier.member)
        bob = group_ctx(group_id="100", sender_id="u_bob", tier=TrustTier.member)
        untrusted = group_ctx(group_id="100", sender_id="u_anon", tier=TrustTier.untrusted)

        r_active = await engine.execute_tool(
            alice,
            "memory_remember",
            {"visibility": "self", "title": "Active", "summary": "Currently active"},
        )
        r_retired = await engine.execute_tool(
            alice,
            "memory_remember",
            {"visibility": "self", "title": "Retired", "summary": "Will be retired"},
        )
        r_superseded = await engine.execute_tool(
            alice,
            "memory_remember",
            {"visibility": "self", "title": "Superseded", "summary": "Will be superseded"},
        )
        assert r_active.ok and r_retired.ok and r_superseded.ok

        # Put r_retired in retired state and r_superseded in superseded state
        assert (
            await engine.execute_tool(alice, "memory_retire", {"ref": r_retired.data["ref"]})
        ).ok is True
        clock.advance(seconds=5)
        await engine.admin_upsert_artifact(
            system_ctx(),
            scope_id="group:im:100:user:u_alice",
            kind=ArtifactKind.fact,
            title="Replacement",
            summary="Supersedes old fact",
            supersedes=(r_superseded.data["artifact_id"],),
        )

        # Unauthorized caller (Bob) gets identical permission_denied for all 3 lifecycle states
        bob_results = [
            await engine.execute_tool(bob, "memory_retire", {"ref": ref})
            for ref in (
                r_active.data["ref"],
                r_retired.data["ref"],
                r_superseded.data["ref"],
            )
        ]
        assert all(not r.ok and r.error_code == "permission_denied" for r in bob_results)
        assert len({r.message for r in bob_results}) == 1

        # Untrusted caller also gets permission_denied
        u_res = await engine.execute_tool(untrusted, "memory_retire", {"ref": r_active.data["ref"]})
        assert u_res.ok is False and u_res.error_code == "permission_denied"

        # Authorized caller (Alice) gets conflict on retired/superseded and ok on active
        assert (
            await engine.execute_tool(alice, "memory_retire", {"ref": r_retired.data["ref"]})
        ).error_code == "conflict"
        assert (
            await engine.execute_tool(alice, "memory_retire", {"ref": r_superseded.data["ref"]})
        ).error_code == "conflict"
        assert (
            await engine.execute_tool(alice, "memory_retire", {"ref": r_active.data["ref"]})
        ).ok is True
        assert (
            await engine.execute_tool(alice, "memory_retire", {"ref": r_active.data["ref"]})
        ).error_code == "conflict"

        # Missing ref returns not_found
        missing = await engine.execute_tool(
            alice,
            "memory_retire",
            {"ref": format_artifact_ref("atomic_memory", generate_uuidv7())},
        )
        assert missing.ok is False and missing.error_code == "not_found"
