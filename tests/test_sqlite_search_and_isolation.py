# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Black-box SQLite search, isolation, CJK tokenization, decay, capping, and cancellation tests."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from _sqlite_helpers import (
    T0,
    T1,
    commit,
    commit_item,
    group_ctx,
    make_artifact,
    make_source,
    unit_vec,
)

from locimem import (
    ArtifactKind,
    DecayPolicy,
    IMAccessContext,
    IMScopePolicy,
    TrustTier,
    ValidationError,
)
from locimem.identifiers import format_artifact_ref, format_source_ref, generate_uuidv7
from locimem.models import (
    ArtifactLineage,
    EmbeddingPayload,
    ExplicitAccessRequest,
    ScopeFilter,
    SearchRequest,
)
from locimem.storage import SQLiteMemoryStore


async def test_dm_zero_leakage_literal_prefix_safety_and_tenant_dim_isolation(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "isolation.db"
    policy = IMScopePolicy()
    dm_canary = "CANARY_DM_SECRET_9F3A"

    dm_ctx = IMAccessContext(
        tenant_id="t1",
        channel_kind="dm",
        platform="im",
        persona_id="p1",
        group_id=None,
        sender_id="u_alice",
        sender_trust_tier=TrustTier.member,
    )
    g1_ctx, g_pct_ctx, g_star_ctx, g_other_ctx = (
        group_ctx("g_100"),
        group_ctx("g%100"),
        group_ctx("g*100"),
        group_ctx("gX100"),
    )

    dm_scope = policy.channel_scope(dm_ctx)
    g1_user = policy.write_scope(g1_ctx, "self")
    g_pct_user = policy.write_scope(g_pct_ctx, "self")
    g_star_user = policy.write_scope(g_star_ctx, "self")
    g_other_user = policy.write_scope(g_other_ctx, "self")

    async with SQLiteMemoryStore(db_path) as store:
        dm_src = make_source(
            scope_id=dm_scope, content=f"spare key under blue flowerpot {dm_canary}"
        )
        await store.append_source(dm_src)

        dm_art = make_artifact(
            scope_id=dm_scope, title="Spare key", summary=f"blue flowerpot {dm_canary}"
        )
        g1_art = make_artifact(scope_id=g1_user, title="g_100", summary="blue flowerpot g_100")
        g_pct_art = make_artifact(
            scope_id=g_pct_user, title="g%100", summary="blue flowerpot g%100"
        )
        g_star_art = make_artifact(
            scope_id=g_star_user, title="g*100", summary="blue flowerpot g*100"
        )
        g_other_art = make_artifact(
            scope_id=g_other_user, title="gX100", summary="blue flowerpot gX100"
        )
        persona_art = make_artifact(
            scope_id="persona:p1",
            trust_tier=TrustTier.system,
            decay_policy=DecayPolicy.none,
            title="Persona bio",
            summary="helpful assistant",
        )

        emb2 = EmbeddingPayload(vector=unit_vec([1.0, 0.0]), embedding_fingerprint="shared-fp")
        await commit(
            store,
            *(
                commit_item(
                    a,
                    source_id=dm_src.source_id if a is dm_art else None,
                    source_scope_id=dm_scope if a is dm_art else None,
                    embedding=emb2,
                )
                for a in (dm_art, g1_art, g_pct_art, g_star_art, g_other_art, persona_art)
            ),
        )

        # Multi-tenant isolation: tenant t2 uses same fingerprint with different dim (4 vs 2)
        t2_art = make_artifact(
            tenant_id="t2", scope_id=g1_user, title="Tenant 2", summary="blue flowerpot"
        )
        emb4 = EmbeddingPayload(
            vector=unit_vec([1.0, 0.0, 0.0, 0.0]), embedding_fingerprint="shared-fp"
        )
        await commit(store, commit_item(t2_art, embedding=emb4), tenant_id="t2")

        # Same tenant t1 with same fingerprint but mismatched dim -> ValidationError
        with pytest.raises(ValidationError):
            await commit(store, commit_item(make_artifact(scope_id=g1_user), embedding=emb4))

        # Group g_100 read_filter sees own scope + persona, never dm:, other groups, or t2
        g1_filter = policy.read_filter(g1_ctx)
        resp = await store.search(
            SearchRequest(
                scope_filter=g1_filter,
                now=T1,
                query=f"blue flowerpot {dm_canary}",
                query_embedding=emb2,
                limit=20,
                include_sources=True,
            )
        )
        recalled_scopes = {h.scope_id for h in resp.hits}
        assert recalled_scopes == {g1_user, "persona:p1"}
        serialized = resp.model_dump_json()
        assert dm_canary not in serialized and dm_canary.lower() not in serialized.lower()
        assert all(
            h.ref
            not in (
                format_artifact_ref(t2_art.family, t2_art.artifact_id),
                format_source_ref(dm_src.source_id),
            )
            for h in resp.hits
        )

        assert await store.get_artifact(g1_filter, dm_art.artifact_id) is None
        assert await store.get_artifact(g1_filter, g_other_art.artifact_id) is None
        assert await store.get_artifact(g1_filter, t2_art.artifact_id) is None
        assert (
            await store.get_evidence(
                g1_filter, format_artifact_ref(dm_art.family, dm_art.artifact_id)
            )
            is None
        )
        assert await store.get_evidence(g1_filter, format_source_ref(dm_src.source_id)) is None

        # Literal prefix isolation for % and * encoded segments
        for ctx, expected_scope in ((g_pct_ctx, g_pct_user), (g_star_ctx, g_star_user)):
            r = await store.search(
                SearchRequest(
                    scope_filter=policy.read_filter(ctx),
                    now=T1,
                    query="blue flowerpot",
                    limit=10,
                    include_sources=False,
                )
            )
            assert {h.scope_id for h in r.hits} == {expected_scope}


async def test_cjk_multilingual_tokenization_escaping_and_raw_fallback(tmp_path: Path) -> None:
    db_path = tmp_path / "tokenizer.db"
    scope = "group:im:100"
    filt = ScopeFilter(tenant_id="t1", exact_scopes=(scope,))

    async with SQLiteMemoryStore(db_path) as store:
        arts = [
            make_artifact(scope_id=scope, title="宠物偏好", summary="喜欢养猫和喝茶"),
            make_artifact(scope_id=scope, title="备用钥匙", summary="钥匙藏在蓝色花盆下面"),
            make_artifact(scope_id=scope, title="噪音句子", summary="我的电脑在了桌子上面"),
            make_artifact(
                scope_id=scope,
                title="技术栈",
                summary="平时用 Python3 和 café résumé 以及 İstanbul 笔记 𠮷 ひらがな 한글",
            ),
            make_artifact(
                scope_id=scope,
                family="other_family",
                title="SQL保留字",
                summary="讨论 AND OR NOT NEAR 操作符",
            ),
            make_artifact(scope_id=scope, title="尾部词元", summary="tail_token_beyond_64"),
        ]
        await commit(store, *(commit_item(a) for a in arts))

        s_user = make_source(
            scope_id=scope,
            content="fallback_needle\r\nline2\x00\u202ehidden_ctrl",
        )
        s_bot = make_source(scope_id=scope, role="assistant", content="fallback_needle bot")
        s_untrusted = make_source(
            scope_id=scope, tier=TrustTier.untrusted, content="fallback_needle untrusted"
        )
        # First 4096 bytes are pure newlines -> sanitizes to empty summary and is skipped
        s_empty_summary = make_source(scope_id=scope, content=("\n" * 4096) + "blanksummaryonly")
        for s in (s_user, s_bot, s_untrusted, s_empty_summary):
            await store.append_source(s)

        async def _q(
            query: str,
            *,
            include_sources: bool = False,
            families: tuple[str, ...] | None = None,
        ):
            return await store.search(
                SearchRequest(
                    scope_filter=filt,
                    now=T1,
                    query=query,
                    families=families,
                    limit=10,
                    include_sources=include_sources,
                )
            )

        assert [h.title for h in (await _q("猫")).hits] == ["宠物偏好"]
        # Multi-char CJK query uses bigrams only, suppressing single-char noise ("在"/"面")
        assert [h.title for h in (await _q("藏在蓝色花盆下面")).hits] == ["备用钥匙"]
        assert [h.title for h in (await _q("Ｐｙｔｈｏｎ３")).hits] == ["技术栈"]
        assert [h.title for h in (await _q("café")).hits] == ["技术栈"]
        assert [h.title for h in (await _q("résumé")).hits] == ["技术栈"]
        assert (await _q("é")).hits == []
        assert [h.title for h in (await _q("istanbul")).hits] == ["技术栈"]
        assert [h.title for h in (await _q("İSTANBUL")).hits] == ["技术栈"]
        assert [h.title for h in (await _q("𠮷")).hits] == ["技术栈"]
        assert [h.title for h in (await _q("ひらがな")).hits] == ["技术栈"]
        assert [h.title for h in (await _q("한글")).hits] == ["技术栈"]
        assert [h.title for h in (await _q('AND OR NOT NEAR " * : ^ ( )')).hits] == ["SQL保留字"]
        assert (await _q("!!! ??? ... --- 😀🔥")).hits == []

        # Query exceeding 64 unique tokens truncates deterministically after token #64
        over_cap_query = " ".join(f"qtok{i}" for i in range(64)) + " tail_token_beyond_64"
        assert (await _q(over_cap_query)).hits == []

        # families never filters raw sources; assistant/untrusted/empty-summary never appear
        r_fb = await _q("fallback_needle", include_sources=True, families=("other_family",))
        assert len(r_fb.hits) == 1
        fb_hit = r_fb.hits[0]
        assert fb_hit.record_type == "source"
        assert fb_hit.ref == format_source_ref(s_user.source_id)
        assert "\n" not in fb_hit.title and "\x00" not in fb_hit.title
        assert "\u202e" not in fb_hit.title and "\r" not in fb_hit.summary
        assert (await _q("blanksummaryonly", include_sources=True)).hits == []


async def test_four_stage_pipeline_degradation_decay_capping_and_explicit_access(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "pipeline.db"
    scope = "group:im:100"
    filt = ScopeFilter(tenant_id="t1", exact_scopes=(scope,))
    emb_v1 = EmbeddingPayload(vector=unit_vec([1.0, 0.0]), embedding_fingerprint="fp-v1")

    async with SQLiteMemoryStore(db_path) as store:
        # Decay driven by request.now (episodic decays; none stays 1.0; huge strength safe).
        art_ep = make_artifact(
            scope_id=scope,
            title="Decay target",
            summary="identical signal alpha",
            decay_policy=DecayPolicy.episodic,
            trust_tier=TrustTier.member,
        )
        art_none = make_artifact(
            scope_id=scope,
            title="Decay target",
            summary="identical signal alpha",
            decay_policy=DecayPolicy.none,
            kind=ArtifactKind.constraint,
            trust_tier=TrustTier.scope_admin,
        )
        art_huge = make_artifact(
            scope_id=scope,
            title="Huge strength",
            summary="extreme_strength_needle",
            decay_policy=DecayPolicy.episodic,
            strength=1e307,
        )
        await commit(
            store,
            commit_item(art_ep, origin_sender_id="u_alice", embedding=emb_v1),
            commit_item(art_none, origin_sender_id="u_admin", embedding=emb_v1),
            commit_item(art_huge),
        )

        resp_decay = await store.search(
            SearchRequest(
                scope_filter=filt,
                now=T0 + timedelta(days=60),
                query="identical signal alpha",
                query_embedding=emb_v1,
                limit=5,
                include_sources=False,
            )
        )
        assert [h.ref for h in resp_decay.hits] == [
            format_artifact_ref(art_none.family, art_none.artifact_id),
            format_artifact_ref(art_ep.family, art_ep.artifact_id),
        ]
        assert resp_decay.hits[0].score > resp_decay.hits[1].score
        assert resp_decay.hits[0].score_breakdown["decay"] == 1.0
        assert 0.0 < resp_decay.hits[1].score_breakdown["decay"] < 0.95

        r_huge = await store.search(
            SearchRequest(
                scope_filter=filt,
                now=T0 + timedelta(days=365),
                query="extreme_strength_needle",
                limit=5,
                include_sources=False,
            )
        )
        assert len(r_huge.hits) == 1
        assert r_huge.hits[0].score_breakdown["decay"] == pytest.approx(1.0)

        # Online search never passively reinforces strength or last_accessed_at
        ep_before = await store.get_artifact(filt, art_ep.artifact_id)
        assert ep_before is not None
        assert ep_before.artifact.last_accessed_at is None and ep_before.artifact.strength == 1.0

        # Fingerprint/dim mismatch degrades cleanly to lexical search
        resp_deg = await store.search(
            SearchRequest(
                scope_filter=filt,
                now=T0,
                query="identical signal alpha",
                query_embedding=EmbeddingPayload(
                    vector=unit_vec([1.0, 0.0, 0.0, 0.0]), embedding_fingerprint="fp-other"
                ),
                limit=5,
                include_sources=False,
            )
        )
        assert len(resp_deg.hits) == 2
        assert all(h.score_breakdown["vector"] == 0.0 for h in resp_deg.hits)
        assert all(isinstance(v, float) and v >= 0.0 for v in resp_deg.latencies_ms.values())

        # Empty whitespace query + no embedding -> empty response
        resp_empty = await store.search(
            SearchRequest(
                scope_filter=filt,
                now=T0,
                query="   ",
                query_embedding=None,
                limit=5,
                include_sources=True,
            )
        )
        assert resp_empty.hits == [] and resp_empty.total_candidates == 0

        # record_explicit_access: monotonic timestamp, non-clamping max_strength, decay anchor reset
        t_later, t_earlier = T0 + timedelta(days=60), T0 + timedelta(days=30)
        await store.record_explicit_access(
            ExplicitAccessRequest(
                tenant_id="t1",
                scope_id=scope,
                artifact_id=art_ep.artifact_id,
                accessed_at=t_later,
                strength_delta=0.6,
                max_strength=1.5,
            )
        )
        await store.record_explicit_access(
            ExplicitAccessRequest(
                tenant_id="t1",
                scope_id=scope,
                artifact_id=art_ep.artifact_id,
                accessed_at=t_earlier,
                strength_delta=0.6,
                max_strength=1.2,
            )
        )
        # Missing artifact is a safe no-op
        await store.record_explicit_access(
            ExplicitAccessRequest(
                tenant_id="t1",
                scope_id=scope,
                artifact_id=generate_uuidv7(),
                accessed_at=t_later,
                strength_delta=0.5,
            )
        )
        ep_after = await store.get_artifact(filt, art_ep.artifact_id)
        assert ep_after is not None
        assert ep_after.artifact.last_accessed_at == t_later
        assert ep_after.artifact.strength == 1.5

        resp_refreshed = await store.search(
            SearchRequest(
                scope_filter=filt,
                now=t_later,
                query="identical signal alpha",
                query_embedding=emb_v1,
                limit=5,
                include_sources=False,
            )
        )
        ep_hit = next(
            h
            for h in resp_refreshed.hits
            if h.ref == format_artifact_ref(art_ep.family, art_ep.artifact_id)
        )
        assert ep_hit.score_breakdown["decay"] == pytest.approx(1.0)

        # max_per_sender cap before limit (backfill), admin exemption, and UTF-8 ref tie-break.
        cap_scope = "group:im:200"
        cap_filt = ScopeFilter(tenant_id="t1", exact_scopes=(cap_scope,))
        bob_ids = sorted([generate_uuidv7(), generate_uuidv7()])

        cap_items = [
            commit_item(
                make_artifact(scope_id=cap_scope, title=f"Spam {i}"),
                origin_sender_id="u_spammer",
                embedding=EmbeddingPayload(vector=unit_vec(v), embedding_fingerprint="fp-cap"),
            )
            for i, v in enumerate(([1.0, 0.0], [0.99, 0.14], [0.98, 0.20]))
        ]
        cap_items.append(
            commit_item(
                make_artifact(
                    scope_id=cap_scope,
                    title="Admin rule",
                    trust_tier=TrustTier.scope_admin,
                    decay_policy=DecayPolicy.none,
                ),
                origin_sender_id="u_spammer",  # exempt from member cap
                embedding=EmbeddingPayload(
                    vector=unit_vec([0.97, 0.24]), embedding_fingerprint="fp-cap"
                ),
            )
        )
        for bid in reversed(bob_ids):
            cap_items.append(
                commit_item(
                    make_artifact(artifact_id=bid, scope_id=cap_scope, title="Bob fact"),
                    origin_sender_id="u_bob",
                    embedding=EmbeddingPayload(
                        vector=unit_vec([0.80, 0.60]), embedding_fingerprint="fp-cap"
                    ),
                )
            )
        await commit(store, *cap_items)

        cap_query_emb = EmbeddingPayload(
            vector=unit_vec([1.0, 0.0]), embedding_fingerprint="fp-cap"
        )
        resp_cap = await store.search(
            SearchRequest(
                scope_filter=cap_filt,
                now=T0,
                query="",
                query_embedding=cap_query_emb,
                limit=3,
                include_sources=False,
                max_per_sender=1,
            )
        )
        assert resp_cap.total_candidates == 6
        assert resp_cap.capped_hits == 2
        assert [h.title for h in resp_cap.hits[:2]] == ["Spam 0", "Admin rule"]
        assert resp_cap.hits[2].ref == format_artifact_ref("atomic_memory", bob_ids[0])

        # Equal-score tie-break strictly follows ref UTF-8 ascending order
        resp_tie = await store.search(
            SearchRequest(
                scope_filter=cap_filt,
                now=T0,
                query="",
                query_embedding=cap_query_emb,
                limit=6,
                include_sources=False,
            )
        )
        bob_hits = [h for h in resp_tie.hits if h.origin_sender_ids == ("u_bob",)]
        assert bob_hits[0].score == bob_hits[1].score
        assert [h.ref for h in bob_hits] == [
            format_artifact_ref("atomic_memory", bid) for bid in bob_ids
        ]

        # Multi-speaker origin_sender_ids: skipping a joint hit does NOT consume the other's slot
        joint_scope = "group:im:201"
        joint_filt = ScopeFilter(tenant_id="t1", exact_scopes=(joint_scope,))
        a_alice = make_artifact(scope_id=joint_scope, title="Alice solo", summary="joint")
        a_joint = make_artifact(scope_id=joint_scope, title="Alice+Bob joint", summary="joint")
        a_bob = make_artifact(scope_id=joint_scope, title="Bob solo", summary="joint")
        await commit(
            store,
            commit_item(
                a_alice,
                origin_sender_id="u_alice",
                embedding=EmbeddingPayload(
                    vector=unit_vec([1.0, 0.0]), embedding_fingerprint="fp-j"
                ),
            ),
            commit_item(
                a_joint,
                origin_sender_id="u_alice",
                extra_lineages=(
                    ArtifactLineage(
                        artifact_id=a_joint.artifact_id,
                        source_id=None,
                        origin_sender_id="u_bob",
                        origin_trust_tier=TrustTier.member,
                    ),
                ),
                embedding=EmbeddingPayload(
                    vector=unit_vec([0.95, 0.31]), embedding_fingerprint="fp-j"
                ),
            ),
            commit_item(
                a_bob,
                origin_sender_id="u_bob",
                embedding=EmbeddingPayload(
                    vector=unit_vec([0.85, 0.53]), embedding_fingerprint="fp-j"
                ),
            ),
        )
        r_joint = await store.search(
            SearchRequest(
                scope_filter=joint_filt,
                now=T0,
                query="",
                query_embedding=EmbeddingPayload(
                    vector=unit_vec([1.0, 0.0]), embedding_fingerprint="fp-j"
                ),
                limit=2,
                include_sources=False,
                max_per_sender=1,
            )
        )
        assert r_joint.total_candidates == 3
        assert r_joint.capped_hits == 1
        assert [h.title for h in r_joint.hits] == ["Alice solo", "Bob solo"]

        # Pure-vector cosine floor (0.35) filters dense noise without blocking lexical hits
        cos_scope = "group:im:202"
        cos_filt = ScopeFilter(tenant_id="t1", exact_scopes=(cos_scope,))
        a_low = make_artifact(scope_id=cos_scope, title="Low cosine", summary="lexical_anchor_low")
        a_high = make_artifact(scope_id=cos_scope, title="High cosine", summary="other_topic_high")
        await commit(
            store,
            commit_item(
                a_low,
                embedding=EmbeddingPayload(
                    vector=unit_vec([0.30, 0.9539]), embedding_fingerprint="fp-cos"
                ),
            ),
            commit_item(
                a_high,
                embedding=EmbeddingPayload(
                    vector=unit_vec([0.40, 0.9165]), embedding_fingerprint="fp-cos"
                ),
            ),
        )
        cos_query = EmbeddingPayload(vector=unit_vec([1.0, 0.0]), embedding_fingerprint="fp-cos")
        r_vec_only = await store.search(
            SearchRequest(
                scope_filter=cos_filt,
                now=T0,
                query="",
                query_embedding=cos_query,
                limit=5,
                include_sources=False,
            )
        )
        assert [h.title for h in r_vec_only.hits] == ["High cosine"]

        r_hybrid_low = await store.search(
            SearchRequest(
                scope_filter=cos_filt,
                now=T0,
                query="lexical_anchor_low",
                query_embedding=cos_query,
                limit=5,
                include_sources=False,
            )
        )
        assert {h.title for h in r_hybrid_low.hits} == {"Low cosine", "High cosine"}


async def test_asyncio_cancelled_error_rolls_back_and_propagates_untouched(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cancel.db"
    scope = "group:im:100"
    filt = ScopeFilter(tenant_id="t1", exact_scopes=(scope,))

    async with SQLiteMemoryStore(db_path, busy_timeout_ms=3000) as store:
        # Hold external WAL write lock so public append_source blocks inside BEGIN IMMEDIATE
        blocker = sqlite3.connect(db_path, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            t_active = asyncio.create_task(
                store.append_source(make_source(scope_id=scope, content="in-flight cancelled"))
            )
            await asyncio.sleep(0.05)
            t_queued = asyncio.create_task(
                store.append_source(make_source(scope_id=scope, content="queued cancelled"))
            )
            await asyncio.sleep(0.02)

            t_queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t_queued

            t_active.cancel()
            blocker.execute("ROLLBACK")
            with pytest.raises(asyncio.CancelledError):
                await t_active
        finally:
            blocker.close()

        seed_art = make_artifact(
            scope_id=scope, title="Cancel check", summary="searchable after cancellation"
        )
        await commit(store, commit_item(seed_art))

        search_req = SearchRequest(
            scope_filter=filt,
            now=T1,
            query="searchable cancellation",
            limit=5,
            include_sources=True,
        )
        search_task = asyncio.create_task(store.search(search_req))
        search_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await search_task

        # Store remains healthy and cancelled writes were not persisted
        good_src = make_source(scope_id=scope, content="committed after cancel")
        await store.append_source(good_src)
        assert [s.source_id for s in await store.list_pending_sources("t1", 10, scope)] == [
            good_src.source_id
        ]
        resp = await store.search(search_req)
        assert [h.ref for h in resp.hits] == [
            format_artifact_ref(seed_art.family, seed_art.artifact_id)
        ]
