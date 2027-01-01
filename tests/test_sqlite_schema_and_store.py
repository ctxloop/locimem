# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Black-box SQLite storage regression tests: ABI, migrations, concurrency, purge, lineage."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import struct
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
from _sqlite_helpers import (
    T0,
    T1,
    T2,
    commit,
    commit_item,
    group_ctx,
    make_artifact,
    make_source,
    unit_vec,
)

import locimem.storage as storage_pkg
from locimem import (
    ArtifactStatus,
    ConflictError,
    DecayPolicy,
    IMScopePolicy,
    NotFoundError,
    ProcessedState,
    StorageError,
    TrustTier,
    ValidationError,
)
from locimem.identifiers import format_artifact_ref, format_source_ref, generate_uuidv7
from locimem.models import (
    ArtifactLineage,
    EmbeddingPayload,
    ScopeFilter,
    SearchRequest,
    UpdateSourceStateRequest,
)
from locimem.protocols import MemoryStore, SearchIndex
from locimem.storage import SQLiteMemoryStore


async def test_public_surface_and_cross_language_schema_abi(tmp_path: Path) -> None:
    assert storage_pkg.__all__ == ["SQLiteMemoryStore"]

    db_path = tmp_path / "abi.db"
    far_future = datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC)
    pre_epoch = datetime(1969, 12, 31, 23, 59, 59, 999999, tzinfo=UTC)

    async with SQLiteMemoryStore(db_path) as store:
        assert isinstance(store, MemoryStore)
        assert isinstance(store, SearchIndex)

        src_pre = make_source(content="pre epoch event", created_at=pre_epoch)
        src_untrusted = make_source(tier=TrustTier.untrusted, content="anon")
        await store.append_source(src_pre)
        await store.append_source(src_untrusted)

        art = make_artifact(
            scope_id="group:im:100",
            strength=1e100,  # Large finite float must pass strength < 9e999
            valid_from=pre_epoch,
            created_at=far_future,
        )
        art_sys = make_artifact(
            scope_id="persona:p1",
            trust_tier=TrustTier.system,
            decay_policy=DecayPolicy.none,
        )
        await commit(
            store,
            commit_item(
                art,
                source_id=src_pre.source_id,
                source_scope_id="group:im:100",
                embedding=EmbeddingPayload(
                    vector=unit_vec([1.0, 0.0, 0.0]),
                    embedding_fingerprint="fp-abi",
                ),
            ),
            commit_item(art_sys, origin_sender_id="sys"),
        )

        state = await store.get_artifact(
            ScopeFilter(tenant_id="t1", exact_scopes=("group:im:100",)),
            art.artifact_id,
        )
        assert state is not None
        assert state.artifact.valid_from == pre_epoch
        assert state.artifact.created_at == far_future
        assert state.artifact.strength == 1e100

    # Direct native sqlite3 verification of cross-language Schema ABI constraints
    raw = sqlite3.connect(db_path)
    try:
        raw.execute("PRAGMA foreign_keys = ON")
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 1
        assert raw.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert raw.execute("SELECT version, name, checksum FROM schema_migrations").fetchone() == (
            1,
            "initial_schema",
            "2238948b3851194e294e1b34b6d6762ad4c4af2a9a1f6d8f691a05da0df23b83",
        )

        assert raw.execute(
            "SELECT created_at_us, sender_trust_tier FROM sources WHERE source_id = ?",
            (src_pre.source_id,),
        ).fetchone() == (-1, 1)
        assert raw.execute(
            "SELECT sender_trust_tier FROM sources WHERE source_id = ?",
            (src_untrusted.source_id,),
        ).fetchone() == (0,)
        assert raw.execute(
            "SELECT created_at_us, trust_tier, strength FROM artifacts WHERE artifact_id = ?",
            (art.artifact_id,),
        ).fetchone() == (253402300799999999, 1, 1e100)
        assert raw.execute(
            "SELECT trust_tier FROM artifacts WHERE artifact_id = ?",
            (art_sys.artifact_id,),
        ).fetchone() == (3,)

        # STRICT enforcement: BLOB into TEXT, non-numeric TEXT into INTEGER/REAL, float into INTEGER
        strict_bad_sources = [
            (b"\x00" * 36, 1, 0),  # BLOB into TEXT PK
            (generate_uuidv7(), "not_an_int", 0),  # TEXT into INTEGER
            (generate_uuidv7(), 1, 1.5),  # REAL into INTEGER
        ]
        for bad_id, bad_tier, bad_ts in strict_bad_sources:
            with pytest.raises(sqlite3.IntegrityError):
                raw.execute(
                    """
                    INSERT INTO sources (
                        source_id, tenant_id, scope_id, sender_id, sender_name_snapshot,
                        sender_trust_tier, role, content, metadata_json,
                        processed_state, created_at_us
                    ) VALUES (
                        ?, 't1', 'group:im:100', 'u1', NULL, ?, 'user', 'hi', '{}', 'pending', ?
                    )
                    """,
                    (bad_id, bad_tier, bad_ts),
                )

        # strength < 9e999 blocks +Inf, NaN, and STRICT blocks non-numeric TEXT into REAL
        for bad_strength in (float("inf"), float("nan"), "not_a_float"):
            with pytest.raises(sqlite3.IntegrityError):
                raw.execute(
                    """
                    INSERT INTO artifacts (
                        artifact_id, tenant_id, scope_id, family, kind, title, summary,
                        detail_json, valid_from_us, superseded_by, confidence, strength,
                        last_accessed_at_us, status, decay_policy, trust_tier, created_at_us
                    ) VALUES (
                        ?, 't1', 'group:im:100', 'atomic_memory', 'fact', 't', 's', '{}',
                        0, NULL, 0.5, ?, NULL, 'active', 'episodic', 1, 0
                    )
                    """,
                    (generate_uuidv7(), bad_strength),
                )

        # Dual partial unique indexes on artifact_lineage (sourced + sourceless)
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(
                """
                INSERT INTO artifact_lineage (
                    lineage_id, tenant_id, scope_id, artifact_id, source_id,
                    origin_sender_id, origin_trust_tier
                ) VALUES (?, 't1', 'group:im:100', ?, ?, 'u_alice', 1)
                """,
                (generate_uuidv7(), art.artifact_id, src_pre.source_id),
            )
        raw.execute(
            """
            INSERT INTO artifact_lineage (
                lineage_id, tenant_id, scope_id, artifact_id, source_id,
                origin_sender_id, origin_trust_tier
            ) VALUES (?, 't1', 'group:im:100', ?, NULL, 'u_bob', 1)
            """,
            (generate_uuidv7(), art.artifact_id),
        )
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(
                """
                INSERT INTO artifact_lineage (
                    lineage_id, tenant_id, scope_id, artifact_id, source_id,
                    origin_sender_id, origin_trust_tier
                ) VALUES (?, 't1', 'group:im:100', ?, NULL, 'u_bob', 1)
                """,
                (generate_uuidv7(), art.artifact_id),
            )

        # LENGTH(vector_blob) = vector_dim * 4
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(
                """
                INSERT INTO artifact_embeddings (
                    artifact_id, tenant_id, scope_id, embedding_fingerprint,
                    vector_dim, vector_blob, created_at_us
                ) VALUES (?, 't1', 'group:im:100', 'fp-bad', 3, ?, 0)
                """,
                (generate_uuidv7(), b"\x00" * 8),
            )
    finally:
        raw.close()


@pytest.mark.parametrize(
    "tamper_sql",
    [
        "PRAGMA user_version = 99",
        "PRAGMA user_version = 0",
        f"UPDATE schema_migrations SET checksum = '{'0' * 64}' WHERE version = 1",
        "UPDATE schema_migrations SET name = 'tampered_name' WHERE version = 1",
        "UPDATE schema_migrations SET version = 2 WHERE version = 1",
    ],
    ids=[
        "future_version",
        "user_version_mismatch",
        "tampered_checksum",
        "tampered_name",
        "version_gap",
    ],
)
async def test_migration_gate_fail_closed(tmp_path: Path, tamper_sql: str) -> None:
    db_path = tmp_path / "gate.db"
    async with SQLiteMemoryStore(db_path):
        pass

    raw = sqlite3.connect(db_path)
    raw.execute(tamper_sql)
    raw.commit()
    raw.close()

    with pytest.raises(StorageError) as exc_info:
        async with SQLiteMemoryStore(db_path):
            pass
    assert exc_info.value.retryable is False


async def test_concurrent_supersede_race_and_n_to_1_supersede(tmp_path: Path) -> None:
    db_path = tmp_path / "concurrency.db"
    scope = "group:im:100:user:u_alice"
    src_scope = "group:im:100"
    filt = ScopeFilter(tenant_id="t1", exact_scopes=(scope,))

    async with SQLiteMemoryStore(db_path) as store:
        src = make_source(scope_id=src_scope, content="initial fact")
        await store.append_source(src)

        a1 = make_artifact(scope_id=scope, title="Fact 1", summary="lives in Beijing")
        a2 = make_artifact(scope_id=scope, title="Fact 2", summary="works in Beijing")
        await commit(
            store,
            commit_item(a1, source_id=src.source_id, source_scope_id=src_scope),
            commit_item(a2, source_id=src.source_id, source_scope_id=src_scope),
        )

        # 8 concurrent coroutines race to supersede a1 -> 1 succeeds, 7 raise ConflictError
        async def _try_supersede(idx: int) -> str:
            cand = make_artifact(scope_id=scope, title=f"Winner {idx}", created_at=T1)
            res = await commit(
                store,
                commit_item(
                    cand,
                    source_id=src.source_id,
                    source_scope_id=src_scope,
                    supersedes=(a1.artifact_id,),
                ),
            )
            return res[0].artifact_id

        results = await asyncio.gather(
            *(_try_supersede(i) for i in range(8)), return_exceptions=True
        )
        winners = [r for r in results if isinstance(r, str)]
        assert len(winners) == 1
        assert sum(isinstance(r, ConflictError) for r in results) == 7

        winner_id = winners[0]
        a1_state = await store.get_artifact(filt, a1.artifact_id)
        assert a1_state is not None
        assert a1_state.artifact.superseded_by == winner_id
        assert a1_state.artifact.status == ArtifactStatus.active

        # N->1 supersede merges winner_id and a2 atomically
        merged = make_artifact(scope_id=scope, title="Merged Shanghai", created_at=T2)
        await commit(
            store,
            commit_item(
                merged,
                source_id=src.source_id,
                source_scope_id=src_scope,
                supersedes=(winner_id, a2.artifact_id),
            ),
        )
        for old_id in (winner_id, a2.artifact_id):
            old_state = await store.get_artifact(filt, old_id)
            assert old_state is not None
            assert old_state.artifact.superseded_by == merged.artifact_id

        # Supersede errors: missing -> NotFoundError; wrong family / older -> ValidationError
        with pytest.raises(NotFoundError):
            await commit(
                store,
                commit_item(
                    make_artifact(scope_id=scope, created_at=T2),
                    supersedes=(generate_uuidv7(),),
                ),
            )
        with pytest.raises(ValidationError):
            await commit(
                store,
                commit_item(
                    make_artifact(scope_id=scope, family="other_family", created_at=T2),
                    supersedes=(merged.artifact_id,),
                ),
            )
        with pytest.raises(ValidationError):
            await commit(
                store,
                commit_item(
                    make_artifact(scope_id=scope, created_at=T0),
                    supersedes=(merged.artifact_id,),
                ),
            )

        # Duplicate PK race on append_source -> 1 success, 5 ConflictError
        dup_id = generate_uuidv7()
        src_races = await asyncio.gather(
            *(store.append_source(make_source(source_id=dup_id)) for _ in range(6)),
            return_exceptions=True,
        )
        assert sum(r is None for r in src_races) == 1
        assert sum(isinstance(r, ConflictError) for r in src_races) == 5


async def test_purge_scopes_complete_incomplete_guard_and_anti_resurrection(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "purge.db"
    policy = IMScopePolicy()
    g1_scope, g1_user, g2_scope = "group:im:100", "group:im:100:user:u_alice", "group:im:200"

    async with SQLiteMemoryStore(db_path) as store:
        s1 = make_source(scope_id=g1_scope, content="secret group 100 token")
        s2 = make_source(scope_id=g2_scope, content="keep group 200 token")
        await store.append_source(s1)
        await store.append_source(s2)

        a1 = make_artifact(scope_id=g1_user, title="Old pref", summary="tea", created_at=T0)
        a2 = make_artifact(scope_id=g1_user, title="New pref", summary="coffee", created_at=T1)
        a3 = make_artifact(scope_id=g1_scope, title="Group note", summary="meeting", created_at=T0)
        a_keep = make_artifact(scope_id=g2_scope, title="Group 200", summary="keep", created_at=T0)

        await commit(
            store,
            commit_item(
                a1,
                source_id=s1.source_id,
                source_scope_id=g1_scope,
                embedding=EmbeddingPayload(vector=unit_vec([1.0, 0.0]), embedding_fingerprint="fp"),
            ),
            commit_item(a3, source_id=s1.source_id, source_scope_id=g1_scope),
            commit_item(a_keep, source_id=s2.source_id, source_scope_id=g2_scope),
        )
        await commit(
            store,
            commit_item(
                a2,
                source_id=s1.source_id,
                source_scope_id=g1_scope,
                supersedes=(a1.artifact_id,),
                embedding=EmbeddingPayload(vector=unit_vec([0.0, 1.0]), embedding_fingerprint="fp"),
            ),
        )

        # Incomplete ScopeFilter (missing :user: prefix) must fail closed without deleting anything
        with pytest.raises(ValidationError):
            await store.purge_scopes(ScopeFilter(tenant_id="t1", exact_scopes=(g1_scope,)))
        assert (
            await store.get_artifact(
                ScopeFilter(tenant_id="t1", exact_scopes=(g1_user,)), a2.artifact_id
            )
            is not None
        )

        # Complete purge_filter deletes 3 artifacts + 1 source = 4
        complete_filter = policy.purge_filter("t1", g1_scope)
        assert await store.purge_scopes(complete_filter) == 4

        # In-flight commit referencing purged source_id fails with ValidationError
        with pytest.raises(ValidationError):
            await commit(
                store,
                commit_item(
                    make_artifact(scope_id=g1_user, title="Zombie"),
                    source_id=s1.source_id,
                    source_scope_id=g1_scope,
                ),
            )

        g1_resp = await store.search(
            SearchRequest(
                scope_filter=complete_filter,
                now=T2,
                query="coffee secret meeting",
                query_embedding=EmbeddingPayload(
                    vector=unit_vec([0.0, 1.0]), embedding_fingerprint="fp"
                ),
                limit=10,
                include_sources=True,
            )
        )
        assert g1_resp.hits == []
        assert (
            await store.get_artifact(
                ScopeFilter(tenant_id="t1", exact_scopes=(g2_scope,)), a_keep.artifact_id
            )
            is not None
        )

    # Confirm zero residual rows across all 8 physical/FTS tables for purged group
    raw = sqlite3.connect(db_path)
    try:
        for table in (
            "artifacts_fts",
            "artifacts_fts_map",
            "sources_fts",
            "sources_fts_map",
            "artifact_embeddings",
            "artifact_lineage",
            "artifacts",
            "sources",
        ):
            cnt = raw.execute(
                f"SELECT COUNT(*) FROM {table} WHERE scope_id = ? OR scope_id LIKE ?",
                (g1_scope, f"{g1_scope}:user:%"),
            ).fetchone()[0]
            assert cnt == 0, f"Residual rows in {table}: {cnt}"
    finally:
        raw.close()


async def test_anti_laundering_source_binding_and_get_evidence(tmp_path: Path) -> None:
    db_path = tmp_path / "lineage.db"
    g_scope, u_scope = "group:im:100", "group:im:100:user:u_alice"

    async with SQLiteMemoryStore(db_path) as store:
        s_user = make_source(
            scope_id=g_scope, sender_id="u_alice", content="Alice likes green tea", created_at=T0
        )
        s_user_2 = make_source(
            scope_id=g_scope, sender_id="u_alice", content="Alice also likes oolong", created_at=T1
        )
        s_untrusted = make_source(
            scope_id=g_scope, sender_id="u_anon", tier=TrustTier.untrusted, content="untrusted"
        )
        s_bot = make_source(scope_id=g_scope, sender_id="bot_1", role="assistant", content="echo")
        for s in (s_user, s_user_2, s_untrusted, s_bot):
            await store.append_source(s)

        # Reject forged sender, forged trust tier, mismatched source_scope_id, and non-whitelisted
        invalid_items = [
            commit_item(
                make_artifact(scope_id=u_scope),
                source_id=s_user.source_id,
                source_scope_id=g_scope,
                origin_sender_id="u_bob",
            ),
            commit_item(
                make_artifact(scope_id=g_scope, trust_tier=TrustTier.scope_admin),
                source_id=s_user.source_id,
                source_scope_id=g_scope,
                origin_trust_tier=TrustTier.scope_admin,
            ),
            commit_item(
                make_artifact(scope_id=u_scope),
                source_id=s_user.source_id,
                source_scope_id="group:im:999",
            ),
            commit_item(
                make_artifact(scope_id=u_scope),
                source_id=s_untrusted.source_id,
                source_scope_id=g_scope,
                origin_sender_id="u_anon",
            ),
            commit_item(
                make_artifact(scope_id=u_scope),
                source_id=s_bot.source_id,
                source_scope_id=g_scope,
                origin_sender_id="bot_1",
            ),
        ]
        for bad_item in invalid_items:
            with pytest.raises(ValidationError):
                await commit(store, bad_item)

        # Valid sourceless write -> get_evidence returns sources=[] and sorted origin_sender_ids
        sourceless_art = make_artifact(
            scope_id="persona:p1",
            trust_tier=TrustTier.system,
            decay_policy=DecayPolicy.none,
            title="Persona rule",
            summary="Always be concise",
        )
        await commit(
            store,
            commit_item(
                sourceless_art,
                origin_sender_id="ops_z",
                extra_lineages=(
                    ArtifactLineage(
                        artifact_id=sourceless_art.artifact_id,
                        source_id=None,
                        origin_sender_id="ops_a",
                        origin_trust_tier=TrustTier.system,
                    ),
                ),
            ),
        )
        ev_sourceless = await store.get_evidence(
            ScopeFilter(tenant_id="t1", exact_scopes=("persona:p1",)),
            format_artifact_ref(sourceless_art.family, sourceless_art.artifact_id),
        )
        assert ev_sourceless is not None
        assert ev_sourceless.sources == []
        assert ev_sourceless.origin_sender_ids == ("ops_a", "ops_z")

        # Multi-source artifact: mark_sources_processed, COUNT(DISTINCT) dedup, and narrow evidence
        sourced_art = make_artifact(scope_id=u_scope, title="Tea", summary="green tea")
        await commit(
            store,
            commit_item(
                sourced_art,
                source_id=s_user.source_id,
                source_scope_id=g_scope,
                extra_lineages=(
                    ArtifactLineage(
                        artifact_id=sourced_art.artifact_id,
                        source_id=s_user_2.source_id,
                        origin_sender_id="u_alice",
                        origin_trust_tier=TrustTier.member,
                    ),
                ),
            ),
            mark_sources_processed=(s_user.source_id, s_user_2.source_id),
        )
        group_filter = ScopeFilter(
            tenant_id="t1", exact_scopes=(g_scope,), scope_prefixes=(f"{g_scope}:user:",)
        )
        assert await store.count_recent_writes(group_filter, "u_alice", T0, TrustTier.member) == 1

        ev_art = await store.get_evidence(
            group_filter, format_artifact_ref(sourced_art.family, sourced_art.artifact_id)
        )
        assert ev_art is not None
        assert [s.source_id for s in ev_art.sources] == [s_user.source_id, s_user_2.source_id]
        assert ev_art.sources[0].processed_state == ProcessedState.processed

        # Narrow filter covering only :user: excludes out-of-scope group: sources in get_evidence
        narrow_ev = await store.get_evidence(
            ScopeFilter(tenant_id="t1", exact_scopes=(u_scope,)),
            format_artifact_ref(sourced_art.family, sourced_art.artifact_id),
        )
        assert narrow_ev is not None and narrow_ev.sources == []

        # Malformed ref and non-whitelisted source refs return None (zero side-channel)
        assert await store.get_evidence(group_filter, "not-a-ref") is None
        assert await store.get_evidence(group_filter, format_source_ref(s_bot.source_id)) is None
        assert (
            await store.get_evidence(group_filter, format_source_ref(s_untrusted.source_id)) is None
        )
        ev_src = await store.get_evidence(group_filter, format_source_ref(s_user.source_id))
        assert ev_src is not None and ev_src.record_type == "source"


async def test_retire_and_restore_artifact_zero_rebuild(tmp_path: Path) -> None:
    db_path = tmp_path / "retire.db"
    scope = "group:im:100"
    filt = ScopeFilter(tenant_id="t1", exact_scopes=(scope,))
    vec = unit_vec([1.0, 0.0])

    async with SQLiteMemoryStore(db_path) as store:
        art = make_artifact(scope_id=scope, title="Kubernetes", summary="Uses k3s in staging")
        await commit(
            store,
            commit_item(
                art,
                embedding=EmbeddingPayload(vector=vec, embedding_fingerprint="fp-r"),
            ),
        )
        req = SearchRequest(
            scope_filter=filt,
            now=T1,
            query="Kubernetes",
            query_embedding=EmbeddingPayload(vector=vec, embedding_fingerprint="fp-r"),
            limit=5,
            include_sources=False,
        )
        assert len((await store.search(req)).hits) == 1

        # Cross-scope and cross-tenant retire return NotFoundError (zero existence side-channel)
        with pytest.raises(NotFoundError):
            await store.retire_artifact("t1", "group:im:999", art.artifact_id)
        with pytest.raises(NotFoundError):
            await store.retire_artifact("t2", scope, art.artifact_id)

        # Retire exits search immediately; preserves lineage evidence & count_recent_writes
        retired = await store.retire_artifact("t1", scope, art.artifact_id)
        assert retired.status == ArtifactStatus.retired and retired.superseded_by is None
        assert (await store.search(req)).hits == []
        assert await store.count_recent_writes(filt, "u_alice", T0, TrustTier.member) == 1
        ev_retired = await store.get_evidence(
            filt, format_artifact_ref(art.family, art.artifact_id)
        )
        assert ev_retired is not None and ev_retired.status == ArtifactStatus.retired

        with pytest.raises(ConflictError):
            await store.retire_artifact("t1", scope, art.artifact_id)
        with pytest.raises(NotFoundError):
            await store.retire_artifact("t1", scope, generate_uuidv7())
        with pytest.raises(NotFoundError):
            await store.restore_artifact("t1", "group:im:999", art.artifact_id)

        # Restore immediately restores both lexical and vector search without index rebuild
        restored = await store.restore_artifact("t1", scope, art.artifact_id)
        assert restored.status == ArtifactStatus.active
        assert len((await store.search(req)).hits) == 1

        with pytest.raises(ConflictError):
            await store.restore_artifact("t1", scope, art.artifact_id)


async def test_prune_unreferenced_sources_protects_cross_scope_and_pending(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "prune.db"
    g_scope, u_scope = "group:im:100", "group:im:100:user:u_alice"

    async with SQLiteMemoryStore(db_path) as store:
        s_pending = make_source(scope_id=g_scope, content="pending old", created_at=T0)
        s_cross = make_source(scope_id=g_scope, content="cross scope ref", created_at=T0)
        s_superseded = make_source(scope_id=g_scope, content="superseded ref", created_at=T0)
        s_retired = make_source(scope_id=g_scope, content="retired ref", created_at=T0)
        s_prune_proc = make_source(
            scope_id=g_scope,
            content="prune_needle proc",
            processed_state=ProcessedState.processed,
            created_at=T0,
        )
        s_prune_fail = make_source(
            scope_id=g_scope,
            content="prune_needle fail",
            processed_state=ProcessedState.failed,
            created_at=T0,
        )
        s_prune_skip = make_source(
            scope_id=g_scope,
            content="prune_needle bot",
            role="assistant",
            processed_state=ProcessedState.skipped,
            created_at=T0,
        )
        s_recent = make_source(
            scope_id=g_scope,
            content="recent proc",
            processed_state=ProcessedState.processed,
            created_at=T2,
        )
        for s in (
            s_pending,
            s_cross,
            s_superseded,
            s_retired,
            s_prune_proc,
            s_prune_fail,
            s_prune_skip,
            s_recent,
        ):
            await store.append_source(s)

        a_old = make_artifact(scope_id=u_scope, title="Old", summary="superseded", created_at=T0)
        a_active = make_artifact(scope_id=u_scope, title="Cross", summary="active", created_at=T1)
        a_retired = make_artifact(scope_id=u_scope, title="Retired", summary="retired")
        await commit(
            store,
            commit_item(a_old, source_id=s_superseded.source_id, source_scope_id=g_scope),
            commit_item(a_retired, source_id=s_retired.source_id, source_scope_id=g_scope),
            mark_sources_processed=(s_superseded.source_id, s_retired.source_id),
        )
        await commit(
            store,
            commit_item(
                a_active,
                source_id=s_cross.source_id,
                source_scope_id=g_scope,
                supersedes=(a_old.artifact_id,),
            ),
            mark_sources_processed=(s_cross.source_id,),
        )
        await store.retire_artifact("t1", u_scope, a_retired.artifact_id)

        assert await store.prune_unreferenced_sources("t1", g_scope, T1) == 3

        # Pruned sources are synchronously removed from sources_fts
        g_filt = ScopeFilter(tenant_id="t1", exact_scopes=(g_scope,))
        resp = await store.search(
            SearchRequest(
                scope_filter=g_filt,
                now=T2,
                query="prune_needle",
                limit=10,
                include_sources=True,
            )
        )
        assert resp.hits == []

        # Pending, active/superseded/retired-referenced, and recent sources remain intact
        assert [s.source_id for s in await store.list_pending_sources("t1", 10, g_scope)] == [
            s_pending.source_id
        ]
        for kept in (s_cross, s_superseded, s_retired, s_recent):
            assert await store.get_evidence(g_filt, format_source_ref(kept.source_id)) is not None


async def test_update_source_state_concurrent_purge_noop_and_whitelist_guard(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "source_state.db"
    g_scope = "group:im:100"

    async with SQLiteMemoryStore(db_path) as store:
        s_user = make_source(scope_id=g_scope, content="user msg")
        s_bot = make_source(scope_id=g_scope, role="assistant", content="bot msg")
        s_untrusted = make_source(scope_id=g_scope, tier=TrustTier.untrusted, content="anon msg")
        for s in (s_user, s_bot, s_untrusted):
            await store.append_source(s)

        for forbidden in (s_bot, s_untrusted):
            with pytest.raises(ValidationError):
                await store.update_source_state(
                    UpdateSourceStateRequest(
                        tenant_id="t1",
                        scope_id=g_scope,
                        source_id=forbidden.source_id,
                        processed_state=ProcessedState.pending,
                    )
                )

        # Valid transition pending -> failed removes source from pending queue
        await store.update_source_state(
            UpdateSourceStateRequest(
                tenant_id="t1",
                scope_id=g_scope,
                source_id=s_user.source_id,
                processed_state=ProcessedState.failed,
            )
        )
        assert await store.list_pending_sources("t1", 10, g_scope) == []

        await store.purge_scopes(
            ScopeFilter(
                tenant_id="t1", exact_scopes=(g_scope,), scope_prefixes=(f"{g_scope}:user:",)
            )
        )
        # Updating a concurrently purged source is a safe no-op
        await store.update_source_state(
            UpdateSourceStateRequest(
                tenant_id="t1",
                scope_id=g_scope,
                source_id=s_user.source_id,
                processed_state=ProcessedState.failed,
            )
        )


@pytest.mark.parametrize(
    "bad_path",
    [":memory:", " :MEMORY: ", "file::memory:?cache=shared", "file:memdb?mode=memory"],
)
def test_in_memory_db_path_rejected_at_init(bad_path: str) -> None:
    with pytest.raises(ValidationError):
        SQLiteMemoryStore(bad_path)


async def test_open_creates_missing_parent_directories(tmp_path: Path) -> None:
    nested_db = tmp_path / "nested" / "bot_data" / "locimem.db"
    assert not nested_db.parent.exists()
    async with SQLiteMemoryStore(nested_db) as store:
        assert nested_db.exists()
        assert await store.list_pending_sources("t1", 10) == []


async def test_commit_artifacts_mid_batch_failure_rolls_back_atomically(tmp_path: Path) -> None:
    db_path = tmp_path / "atomic_rollback.db"
    g_scope, u_scope = "group:im:100", "group:im:100:user:u_alice"
    filt = ScopeFilter(tenant_id="t1", exact_scopes=(u_scope,))

    async with SQLiteMemoryStore(db_path) as store:
        s_valid = make_source(scope_id=g_scope, content="valid source for rollback")
        s_bot = make_source(scope_id=g_scope, role="assistant", content="bot source")
        await store.append_source(s_valid)
        await store.append_source(s_bot)

        # Seed baseline artifact + fingerprint dim=2
        old_art = make_artifact(scope_id=u_scope, title="Original fact", summary="keep intact")
        await commit(
            store,
            commit_item(
                old_art,
                embedding=EmbeddingPayload(
                    vector=unit_vec([1.0, 0.0]), embedding_fingerprint="fp-atom"
                ),
            ),
        )

        # Dim mismatch on item 2 must roll back item 1 & supersede of old_art
        a_first = make_artifact(scope_id=u_scope, title="Should rollback 1", created_at=T1)
        a_second = make_artifact(scope_id=u_scope, title="Bad dim 2", created_at=T1)
        with pytest.raises(ValidationError):
            await commit(
                store,
                commit_item(
                    a_first,
                    supersedes=(old_art.artifact_id,),
                    embedding=EmbeddingPayload(
                        vector=unit_vec([0.0, 1.0]), embedding_fingerprint="fp-atom"
                    ),
                ),
                commit_item(
                    a_second,
                    embedding=EmbeddingPayload(
                        vector=unit_vec([1.0, 0.0, 0.0, 0.0]), embedding_fingerprint="fp-atom"
                    ),
                ),
            )

        old_state = await store.get_artifact(filt, old_art.artifact_id)
        assert old_state is not None and old_state.artifact.superseded_by is None
        assert await store.get_artifact(filt, a_first.artifact_id) is None

        # Invalid mark_sources_processed rolls back item 1 and prior valid mark
        a_third = make_artifact(scope_id=u_scope, title="Should rollback 3", created_at=T2)
        with pytest.raises(ValidationError):
            await commit(
                store,
                commit_item(a_third, source_id=s_valid.source_id, source_scope_id=g_scope),
                mark_sources_processed=(s_valid.source_id, s_bot.source_id),
            )

        assert await store.get_artifact(filt, a_third.artifact_id) is None
        assert [s.source_id for s in await store.list_pending_sources("t1", 10, g_scope)] == [
            s_valid.source_id
        ]


async def test_corrupted_persisted_row_and_vectors_fail_closed(tmp_path: Path) -> None:
    db_path = tmp_path / "corrupt_row.db"
    scope = "group:im:100"
    filt = ScopeFilter(tenant_id="t1", exact_scopes=(scope,))

    async with SQLiteMemoryStore(db_path) as store:
        art_bad_row = make_artifact(scope_id=scope, title="Clean title", summary="row_needle")
        art_nan = make_artifact(scope_id=scope, title="NaN vec", summary="other")
        art_overflow = make_artifact(scope_id=scope, title="Overflow vec", summary="other")
        await commit(
            store,
            commit_item(art_bad_row),
            commit_item(
                art_nan,
                embedding=EmbeddingPayload(
                    vector=unit_vec([1.0, 0.0]), embedding_fingerprint="fp-nan"
                ),
            ),
            commit_item(
                art_overflow,
                embedding=EmbeddingPayload(
                    vector=unit_vec([1.0, 0.0]), embedding_fingerprint="fp-ovf"
                ),
            ),
        )

    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE artifacts SET title = ? WHERE artifact_id = ?",
        ("bad\ntitle", art_bad_row.artifact_id),
    )
    raw.execute(
        "UPDATE artifact_embeddings SET vector_blob = ? WHERE artifact_id = ?",
        (struct.pack("<2f", float("nan"), 0.0), art_nan.artifact_id),
    )
    raw.execute(
        "UPDATE artifact_embeddings SET vector_blob = ? WHERE artifact_id = ?",
        (struct.pack("<2f", 3e38, 3e38), art_overflow.artifact_id),
    )
    raw.commit()
    raw.close()

    async with SQLiteMemoryStore(db_path) as store:
        # Corrupted persisted row raises StorageError(retryable=False) without leaking row text.
        with pytest.raises(StorageError) as exc_get:
            await store.get_artifact(filt, art_bad_row.artifact_id)
        assert exc_get.value.retryable is False
        assert "bad\ntitle" not in str(exc_get.value) and exc_get.value.__cause__ is None

        with pytest.raises(StorageError) as exc_search_row:
            await store.search(
                SearchRequest(
                    scope_filter=filt,
                    now=T1,
                    query="row_needle",
                    limit=5,
                    include_sources=False,
                )
            )
        assert exc_search_row.value.retryable is False
        assert (
            "bad\ntitle" not in str(exc_search_row.value) and exc_search_row.value.__cause__ is None
        )

        # Both NaN vector and finite vector overflowing float32 dot product fail closed
        for fp, qvec in (("fp-nan", [1.0, 0.0]), ("fp-ovf", [1.0, 1.0])):
            with pytest.raises(StorageError) as exc_vec:
                await store.search(
                    SearchRequest(
                        scope_filter=filt,
                        now=T1,
                        query="",
                        query_embedding=EmbeddingPayload(
                            vector=unit_vec(qvec), embedding_fingerprint=fp
                        ),
                        limit=5,
                        include_sources=False,
                    )
                )
            assert exc_vec.value.retryable is False


async def test_connection_cancel_close_drain_and_broken_connection_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "lifecycle.db"

    # Cancelling during connection PRAGMA setup must not leak aiosqlite worker threads.
    threads_before = {t.ident for t in threading.enumerate()}
    store_cancel = SQLiteMemoryStore(db_path)
    entered = asyncio.Event()

    orig_config_write = __import__(
        "locimem.storage._store", fromlist=["configure_write_connection"]
    ).configure_write_connection

    async def _slow_configure_write(*args: Any, **kwargs: Any) -> None:
        entered.set()
        await asyncio.sleep(5)
        await orig_config_write(*args, **kwargs)

    monkeypatch.setattr("locimem.storage._store.configure_write_connection", _slow_configure_write)
    open_task = asyncio.create_task(store_cancel.open())
    await entered.wait()
    open_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await open_task
    await store_cancel.close()
    monkeypatch.undo()
    assert {t.ident for t in threading.enumerate()} <= threads_before

    # close() drains in-flight read before returning.
    store_drain = SQLiteMemoryStore(db_path, read_pool_size=1)
    await store_drain.open()
    await store_drain.append_source(make_source(content="drain check"))

    read_started = asyncio.Event()
    allow_read_finish = asyncio.Event()

    orig_config_read = __import__(
        "locimem.storage._store", fromlist=["configure_read_connection"]
    ).configure_read_connection

    async def _blocking_config_read(*args: Any, **kwargs: Any) -> None:
        await orig_config_read(*args, **kwargs)
        read_started.set()
        await allow_read_finish.wait()

    monkeypatch.setattr("locimem.storage._store.configure_read_connection", _blocking_config_read)
    read_task = asyncio.create_task(store_drain.list_pending_sources("t1", 5))
    await read_started.wait()
    close_task = asyncio.create_task(store_drain.close())
    await asyncio.sleep(0.03)
    assert not close_task.done()

    allow_read_finish.set()
    assert len(await read_task) == 1
    await close_task
    monkeypatch.undo()

    # Broken writer & reader connections report retryable=True and auto-recover on retry.
    async with SQLiteMemoryStore(db_path, read_pool_size=1) as store_rec:
        await store_rec.list_pending_sources("t1", 5)
        assert store_rec._writer_conn is not None
        assert len(store_rec._idle_readers) == 1

        await store_rec._writer_conn.close()
        await store_rec._idle_readers[0].close()

        with pytest.raises(StorageError) as exc_w:
            await store_rec.append_source(make_source(content="first write fails"))
        assert exc_w.value.retryable is True

        await store_rec.append_source(make_source(content="retry write succeeds"))

        with pytest.raises(StorageError) as exc_r:
            await store_rec.list_pending_sources("t1", 5)
        assert exc_r.value.retryable is True

        assert len(await store_rec.list_pending_sources("t1", 5)) >= 2


async def test_explain_query_plan_gates_without_analyze_from_actual_sql(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "eqp_actual.db"
    policy = IMScopePolicy()
    g_scope, u_scope = "group:im:100", "group:im:100:user:u_alice"

    traced_sql: list[str] = []
    real_connect = aiosqlite.connect

    class _TracingConnect:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self._coro = real_connect(*args, **kwargs)

        def __await__(self) -> Any:
            async def _inner() -> aiosqlite.Connection:
                conn = await self._coro
                await conn.set_trace_callback(traced_sql.append)
                return conn

            return _inner().__await__()

    monkeypatch.setattr("locimem.storage._store.aiosqlite.connect", _TracingConnect)

    async with SQLiteMemoryStore(db_path) as store:
        # Seed high-skew data across many scopes with ZERO ANALYZE
        for i in range(60):
            await store.append_source(
                make_source(
                    scope_id=f"group:im:{200 + (i % 15)}",
                    content=f"skewed msg {i}",
                    processed_state=ProcessedState.processed,
                    created_at=T0 + timedelta(seconds=i),
                )
            )
        src = make_source(scope_id=g_scope, content="target pending msg")
        await store.append_source(src)
        art = make_artifact(scope_id=u_scope, title="Target", summary="query plan check")
        await commit(
            store,
            commit_item(
                art,
                source_id=src.source_id,
                source_scope_id=g_scope,
                embedding=EmbeddingPayload(
                    vector=unit_vec([1.0, 0.0]), embedding_fingerprint="fp-eqp"
                ),
            ),
        )

        read_filter = policy.read_filter(group_ctx("100"))

        # Capture exact SQL executed by each public method
        traced_sql.clear()
        await store.list_pending_sources("t1", 10)
        sql_pending_all = [s for s in traced_sql if "FROM sources" in s]

        traced_sql.clear()
        await store.list_pending_sources("t1", 10, scope_id=g_scope)
        sql_pending_scope = [s for s in traced_sql if "FROM sources" in s]

        traced_sql.clear()
        await store.search(
            SearchRequest(
                scope_filter=read_filter,
                now=T1,
                query="query plan",
                query_embedding=EmbeddingPayload(
                    vector=unit_vec([1.0, 0.0]), embedding_fingerprint="fp-eqp"
                ),
                families=("atomic_memory",),
                limit=5,
                include_sources=False,
            )
        )
        sql_vec = [s for s in traced_sql if "artifact_embeddings" in s]
        sql_hydrate = [s for s in traced_sql if "FROM artifact_lineage" in s]

        traced_sql.clear()
        await store.count_recent_writes(read_filter, "u_alice", T0, trust_tier=TrustTier.member)
        sql_count = [s for s in traced_sql if "COUNT(DISTINCT artifact_id)" in s]

        traced_sql.clear()
        await store.purge_scopes(policy.purge_filter("t1", g_scope))
        sql_purge_guard = [s for s in traced_sql if "artifact_lineage l" in s and "LIMIT 1" in s]
        sql_purge_del_art = [s for s in traced_sql if "DELETE FROM artifacts WHERE" in s]

        # Inspect plans BEFORE store.close() runs PRAGMA optimize (strictly zero ANALYZE)
        raw = sqlite3.connect(db_path)
        try:
            raw.execute("PRAGMA foreign_keys = ON")
            assert (
                raw.execute("SELECT 1 FROM sqlite_master WHERE name = 'sqlite_stat1'").fetchone()
                is None
            )

            def _plan(sql: str) -> list[str]:
                return [str(r[3]) for r in raw.execute(f"EXPLAIN QUERY PLAN {sql}")]

            # list_pending_sources (all & scoped) hit idx_sources_pending_queue, zero TEMP B-TREE.
            for captured in (sql_pending_all, sql_pending_scope):
                assert captured
                plan = _plan(captured[0])
                assert any("idx_sources_pending_queue" in line for line in plan), plan
                assert not any("TEMP B-TREE" in line for line in plan), plan

            # Active vector search hits idx_artifacts_active_scope on both arms.
            assert sql_vec
            plan_vec = _plan(sql_vec[0])
            assert sum("idx_artifacts_active_scope" in line for line in plan_vec) == 2, plan_vec

            # Search lineage hydration hits idx_artifact_lineage_artifact.
            assert sql_hydrate
            plan_hyd = _plan(sql_hydrate[0])
            assert any("idx_artifact_lineage_artifact" in line for line in plan_hyd), plan_hyd

            # count_recent_writes (trust_tier) hits idx_artifact_lineage_sender on both arms.
            assert sql_count
            plan_cnt = _plan(sql_count[0])
            assert sum("idx_artifact_lineage_sender" in line for line in plan_cnt) == 2, plan_cnt

            # purge_scopes guard drives sources & DELETE artifacts hits superseded_by index.
            assert sql_purge_guard and sql_purge_del_art
            plan_guard = _plan(sql_purge_guard[0])
            assert not any(
                "idx_artifact_lineage_tenant_source (tenant_id=?)" in line for line in plan_guard
            ), plan_guard
            plan_del_art = _plan(sql_purge_del_art[0])
            assert any("idx_artifacts_superseded_by" in line for line in plan_del_art), plan_del_art
        finally:
            raw.close()


async def test_sqlite_cleanup_and_rollback_warnings_zero_text(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    canary = "SQLITE_SECRET_CANARY_991"
    store = SQLiteMemoryStore(tmp_path / "warn_close.db")
    await store.open()
    orig_conn = store._writer_conn
    assert orig_conn is not None

    class _FaultCloseConn:
        def __getattr__(self, name: str) -> Any:
            return getattr(orig_conn, name)

        async def close(self) -> None:
            await orig_conn.close()
            raise RuntimeError(f"close failed {canary}")

    store._writer_conn = _FaultCloseConn()  # type: ignore[assignment]
    with caplog.at_level(logging.WARNING, logger="locimem.storage"):
        await store.close()

    messages = [r.getMessage() for r in caplog.records]
    assert any("Failed to close SQLite connection during shutdown" in m for m in messages)
    for rec in caplog.records:
        assert rec.exc_info is None
    assert canary not in caplog.text
