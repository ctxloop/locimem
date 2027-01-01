# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""SQLiteMemoryStore implementing MemoryStore and SearchIndex over aiosqlite."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Self

import aiosqlite

from locimem.errors import (
    ConflictError,
    LociMemError,
    NotFoundError,
    StorageError,
    ValidationError,
)
from locimem.identifiers import (
    generate_uuidv7,
    parse_ref,
    validate_scope_id,
    validate_sender_id,
    validate_tenant_id,
    validate_uuidv7,
)
from locimem.models import (
    Artifact,
    ArtifactKind,
    ArtifactState,
    ArtifactStatus,
    CommitArtifactsRequest,
    DecayPolicy,
    EvidenceRecord,
    ExplicitAccessRequest,
    ProcessedState,
    ScopeFilter,
    SearchRequest,
    SearchResponse,
    SourceEvent,
    TrustTier,
    UpdateSourceStateRequest,
)
from locimem.storage._filters import NormalizedScopeFilter, normalize_scope_filter
from locimem.storage._fts import build_fts_match_query, tokenize_for_index
from locimem.storage._schema import (
    INT_TO_TRUST_TIER,
    TRUST_TIER_TO_INT,
    apply_migrations,
    configure_read_connection,
    configure_write_connection,
    datetime_to_us,
    is_lock_error,
    map_sqlite_error,
    us_to_datetime,
    verify_sqlite_runtime,
)
from locimem.storage._search import (
    SUMMARY_BM25_WEIGHT,
    TITLE_BM25_WEIGHT,
    rank_search_snapshot,
)

logger = logging.getLogger(__name__)

_CHUNK_SIZE = 400

_SOURCE_COLUMNS = (
    "source_id, tenant_id, scope_id, sender_id, sender_name_snapshot, "
    "sender_trust_tier, role, content, metadata_json, processed_state, created_at_us"
)

_ARTIFACT_COLUMNS = (
    "artifact_id, tenant_id, scope_id, family, kind, title, summary, "
    "detail_json, valid_from_us, superseded_by, confidence, strength, "
    "last_accessed_at_us, status, decay_policy, trust_tier, created_at_us"
)

_ARTIFACT_CANDIDATE_COLUMNS = (
    "a.artifact_id, a.scope_id, a.family, a.kind, a.title, a.summary, "
    "a.valid_from_us, a.strength, a.last_accessed_at_us, "
    "a.decay_policy, a.trust_tier, a.created_at_us"
)


def _require_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValidationError(f"{name} must be an integer >= 1, got {value!r}")
    return value


def _family_predicate(families: tuple[str, ...] | None) -> tuple[str, list[Any]]:
    if families is None:
        return ("", [])
    if len(families) == 1:
        return (" AND a.family = ?", [families[0]])
    placeholders = ", ".join("?" for _ in families)
    return (f" AND a.family IN ({placeholders})", list(families))


def _encode_json(obj: dict[str, Any]) -> str:
    return json.dumps(obj, allow_nan=False, ensure_ascii=False, separators=(",", ":"))


def _decode_json_object(raw: str, *, field_name: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
    except Exception:
        raise StorageError(
            f"Corrupted JSON in {field_name}",
            retryable=False,
            reason="corrupted_json",
        ) from None
    if not isinstance(parsed, dict):
        raise StorageError(
            f"Expected JSON object in {field_name}, got {type(parsed).__name__}",
            retryable=False,
            reason="corrupted_json",
        )
    return parsed


def _row_to_source(row: Sequence[Any]) -> SourceEvent:
    raw_tier = int(row[5])
    tier = INT_TO_TRUST_TIER.get(raw_tier)
    if tier is None or tier == TrustTier.system:
        raise StorageError(
            f"Corrupted sender_trust_tier in sources: {raw_tier!r}",
            retryable=False,
            reason="corrupted_trust_tier",
        )
    try:
        return SourceEvent(
            source_id=str(row[0]),
            tenant_id=str(row[1]),
            scope_id=str(row[2]),
            sender_id=str(row[3]),
            sender_name_snapshot=None if row[4] is None else str(row[4]),
            sender_trust_tier=tier,  # type: ignore[arg-type]
            role=row[6],
            content=str(row[7]),
            metadata=_decode_json_object(str(row[8]), field_name="sources.metadata_json"),
            processed_state=ProcessedState(str(row[9])),
            created_at=us_to_datetime(int(row[10])),
        )
    except (ValidationError, ValueError):
        raise StorageError(
            "Corrupted persisted source row",
            retryable=False,
            reason="corrupted_row",
        ) from None


def _row_to_artifact(row: Sequence[Any]) -> Artifact:
    raw_tier = int(row[15])
    tier = INT_TO_TRUST_TIER.get(raw_tier)
    if tier is None or tier == TrustTier.untrusted:
        raise StorageError(
            f"Corrupted trust_tier in artifacts: {raw_tier!r}",
            retryable=False,
            reason="corrupted_trust_tier",
        )
    try:
        return Artifact(
            artifact_id=str(row[0]),
            tenant_id=str(row[1]),
            scope_id=str(row[2]),
            family=str(row[3]),
            kind=ArtifactKind(str(row[4])),
            title=str(row[5]),
            summary=str(row[6]),
            detail=_decode_json_object(str(row[7]), field_name="artifacts.detail_json"),
            valid_from=us_to_datetime(int(row[8])),
            superseded_by=None if row[9] is None else str(row[9]),
            confidence=float(row[10]),
            strength=float(row[11]),
            last_accessed_at=None if row[12] is None else us_to_datetime(int(row[12])),
            status=ArtifactStatus(str(row[13])),
            decay_policy=DecayPolicy(str(row[14])),
            trust_tier=tier,  # type: ignore[arg-type]
            created_at=us_to_datetime(int(row[16])),
        )
    except (ValidationError, ValueError):
        raise StorageError(
            "Corrupted persisted artifact row",
            retryable=False,
            reason="corrupted_row",
        ) from None


def _iter_chunks[T](items: Sequence[T], size: int = _CHUNK_SIZE) -> list[Sequence[T]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


class SQLiteMemoryStore:
    """Single-file SQLite backend implementing both MemoryStore and SearchIndex.

    Uses a dedicated writer connection behind a bounded in-process async
    single-writer queue with explicit ``BEGIN IMMEDIATE`` transactions, plus a
    bounded read-only connection pool (``PRAGMA query_only = ON``) with short
    ``BEGIN DEFERRED`` snapshots closed before offloading numpy cosine math.
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        read_pool_size: int = 4,
        busy_timeout_ms: int = 5000,
        synchronous: Literal["NORMAL", "FULL"] = "NORMAL",
        max_pending_writes: int = 256,
        read_pool_timeout_s: float = 5.0,
    ) -> None:
        if not isinstance(db_path, (str, Path)) or not str(db_path).strip():
            raise ValidationError("db_path must be a non-empty file path")
        normalized_path = str(db_path).strip().lower()
        if (
            normalized_path == ":memory:"
            or normalized_path.startswith("file::memory:")
            or "mode=memory" in normalized_path
        ):
            raise ValidationError(
                "SQLiteMemoryStore requires a persistent file path; "
                "in-memory databases are unsupported"
            )
        _require_positive_int(read_pool_size, "read_pool_size")
        _require_positive_int(busy_timeout_ms, "busy_timeout_ms")
        if synchronous not in ("NORMAL", "FULL"):
            raise ValidationError("synchronous must be 'NORMAL' or 'FULL'")
        _require_positive_int(max_pending_writes, "max_pending_writes")
        if (
            isinstance(read_pool_timeout_s, bool)
            or not isinstance(read_pool_timeout_s, (int, float))
            or not math.isfinite(float(read_pool_timeout_s))
            or float(read_pool_timeout_s) <= 0.0
        ):
            raise ValidationError("read_pool_timeout_s must be a positive finite float")

        self._db_path = str(db_path)
        self._read_pool_size = read_pool_size
        self._busy_timeout_ms = busy_timeout_ms
        self._synchronous: Literal["NORMAL", "FULL"] = synchronous
        self._max_pending_writes = max_pending_writes
        self._read_pool_timeout_s = float(read_pool_timeout_s)

        self._init_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._pending_writes = 0
        self._writer_conn: aiosqlite.Connection | None = None

        self._read_semaphore = asyncio.Semaphore(read_pool_size)
        self._idle_readers: list[aiosqlite.Connection] = []
        self._bg_discard_tasks: set[asyncio.Task[None]] = set()

        self._opened = False
        self._closed = False
        self._close_completed = False

    async def __aenter__(self) -> Self:
        await self.open()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.close()

    async def _open_connection(
        self,
        configure: Callable[[aiosqlite.Connection], Awaitable[None]],
    ) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(self._db_path, isolation_level=None)
        try:
            await configure(conn)
        except asyncio.CancelledError:
            self._schedule_discard_close(conn, None)
            raise
        except Exception:
            with contextlib.suppress(Exception):
                await conn.close()
            raise
        return conn

    async def _open_writer_connection(self) -> aiosqlite.Connection:
        async def _configure(conn: aiosqlite.Connection) -> None:
            await verify_sqlite_runtime(conn)
            await configure_write_connection(
                conn,
                busy_timeout_ms=self._busy_timeout_ms,
                synchronous=self._synchronous,
            )

        return await self._open_connection(_configure)

    async def _open_reader_connection(self) -> aiosqlite.Connection:
        async def _configure(conn: aiosqlite.Connection) -> None:
            await configure_read_connection(conn, busy_timeout_ms=self._busy_timeout_ms)

        return await self._open_connection(_configure)

    def _schedule_discard_close(
        self,
        conn: aiosqlite.Connection,
        pending_rollback: asyncio.Task[Any] | None,
        *,
        attempt_rollback: bool = False,
    ) -> None:
        async def _cleanup() -> None:
            if pending_rollback is not None:
                with contextlib.suppress(BaseException):
                    await pending_rollback
            elif attempt_rollback:
                with contextlib.suppress(BaseException):
                    await conn.execute("ROLLBACK")
            try:
                await conn.close()
            except Exception as exc:
                logger.warning(
                    "Failed to close discarded SQLite connection (error_type=%s)",
                    type(exc).__name__,
                )
            except BaseException:
                pass

        task = asyncio.create_task(_cleanup())
        self._bg_discard_tasks.add(task)
        task.add_done_callback(self._bg_discard_tasks.discard)

    async def _rollback_or_discard(
        self,
        conn: aiosqlite.Connection,
        *,
        is_writer: bool,
    ) -> bool:
        """Roll back an active transaction, discarding the connection if rollback is interrupted.

        Returns True if the connection remains clean and reusable, False if discarded.
        """
        rollback_task = asyncio.create_task(conn.execute("ROLLBACK"))
        try:
            await asyncio.shield(rollback_task)
            return True
        except asyncio.CancelledError:
            if is_writer and self._writer_conn is conn:
                self._writer_conn = None
            self._schedule_discard_close(conn, rollback_task)
            raise
        except Exception as exc:
            if "no transaction is active" in str(exc).lower():
                return True
            logger.warning(
                "SQLite rollback failed; discarding connection (role=%s, error_type=%s)",
                "writer" if is_writer else "reader",
                type(exc).__name__,
            )
            if is_writer and self._writer_conn is conn:
                self._writer_conn = None
            self._schedule_discard_close(conn, None)
            return False

    async def open(self) -> None:
        """Initialize connections, verify SQLite runtime/PRAGMAs, and run schema migrations."""
        if self._closed:
            raise StorageError(
                "SQLiteMemoryStore has already been closed",
                retryable=False,
                reason="store_closed",
            )
        if self._opened:
            return

        async with self._init_lock:
            if self._closed:
                raise StorageError(
                    "SQLiteMemoryStore has already been closed",
                    retryable=False,
                    reason="store_closed",
                )
            if self._opened:
                return

            async with self._write_lock:
                conn: aiosqlite.Connection | None = None
                tx_phase: Literal["idle", "starting", "in_tx", "committing"] = "idle"
                try:
                    if not self._db_path.startswith("file:"):
                        parent = Path(self._db_path).parent
                        if not parent.exists():
                            parent.mkdir(parents=True, exist_ok=True)
                    conn = await self._open_writer_connection()
                    tx_phase = "starting"
                    await conn.execute("BEGIN IMMEDIATE")
                    tx_phase = "in_tx"
                    await apply_migrations(conn)
                    tx_phase = "committing"
                    await conn.execute("COMMIT")
                    tx_phase = "idle"
                    self._writer_conn = conn
                    self._opened = True
                except asyncio.CancelledError:
                    if conn is not None:
                        self._schedule_discard_close(
                            conn,
                            None,
                            attempt_rollback=(tx_phase != "idle"),
                        )
                    raise
                except Exception as exc:
                    if conn is not None:
                        if tx_phase in ("in_tx", "committing"):
                            with contextlib.suppress(Exception):
                                await conn.execute("ROLLBACK")
                        with contextlib.suppress(Exception):
                            await conn.close()
                    raise map_sqlite_error(exc, context="open") from exc

    async def close(self) -> None:
        """Gracefully drain active readers/writers and close all connections."""
        self._closed = True
        async with self._close_lock:
            if self._close_completed:
                return

            # Drain all in-flight read operations before closing reader connections.
            acquired_slots = 0
            try:
                for _ in range(self._read_pool_size):
                    await self._read_semaphore.acquire()
                    acquired_slots += 1
                readers = self._idle_readers[:]
                self._idle_readers.clear()
                for rconn in readers:
                    try:
                        await rconn.close()
                    except Exception as exc:
                        logger.warning(
                            "Failed to close SQLite connection during shutdown "
                            "(role=reader, error_type=%s)",
                            type(exc).__name__,
                        )
            finally:
                for _ in range(acquired_slots):
                    self._read_semaphore.release()

            async with self._write_lock:
                wconn = self._writer_conn
                self._writer_conn = None
                if wconn is not None:
                    with contextlib.suppress(Exception):
                        await wconn.execute("PRAGMA optimize")
                    try:
                        await wconn.close()
                    except Exception as exc:
                        logger.warning(
                            "Failed to close SQLite connection during shutdown "
                            "(role=writer, error_type=%s)",
                            type(exc).__name__,
                        )

            while self._bg_discard_tasks:
                await asyncio.gather(*list(self._bg_discard_tasks), return_exceptions=True)

            self._close_completed = True

    async def _ensure_open(self) -> None:
        if self._closed:
            raise StorageError(
                "SQLiteMemoryStore is closed",
                retryable=False,
                reason="store_closed",
            )
        if not self._opened:
            await self.open()

    async def _run_write[T](
        self,
        fn: Callable[[aiosqlite.Connection], Awaitable[T]],
        *,
        context: str = "",
    ) -> T:
        await self._ensure_open()
        if self._pending_writes >= self._max_pending_writes:
            raise StorageError(
                "Write queue capacity exceeded",
                retryable=True,
                reason="write_queue_full",
            )

        self._pending_writes += 1
        try:
            async with self._write_lock:
                if self._closed:
                    raise StorageError(
                        "SQLiteMemoryStore is closed",
                        retryable=False,
                        reason="store_closed",
                    )
                if self._writer_conn is None:
                    try:
                        self._writer_conn = await self._open_writer_connection()
                    except Exception as exc:
                        raise map_sqlite_error(exc, context=context) from exc
                conn = self._writer_conn
                tx_phase: Literal["idle", "starting", "in_tx", "committing"] = "idle"
                try:
                    tx_phase = "starting"
                    await conn.execute("BEGIN IMMEDIATE")
                    tx_phase = "in_tx"
                    result = await fn(conn)
                    tx_phase = "committing"
                    await conn.execute("COMMIT")
                    tx_phase = "idle"
                    return result
                except asyncio.CancelledError:
                    if tx_phase == "starting":
                        if self._writer_conn is conn:
                            self._writer_conn = None
                        self._schedule_discard_close(conn, None, attempt_rollback=True)
                    elif tx_phase in ("in_tx", "committing"):
                        await self._rollback_or_discard(conn, is_writer=True)
                    raise
                except LociMemError:
                    if tx_phase in ("in_tx", "committing"):
                        await self._rollback_or_discard(conn, is_writer=True)
                    raise
                except Exception as exc:
                    if tx_phase == "starting":
                        if not is_lock_error(exc):
                            if self._writer_conn is conn:
                                self._writer_conn = None
                            self._schedule_discard_close(conn, None)
                    elif tx_phase in ("in_tx", "committing"):
                        await self._rollback_or_discard(conn, is_writer=True)
                    raise map_sqlite_error(exc, context=context) from exc
        finally:
            self._pending_writes -= 1

    async def _run_read[T](
        self,
        fn: Callable[[aiosqlite.Connection], Awaitable[T]],
        *,
        context: str = "",
    ) -> T:
        await self._ensure_open()
        try:
            await asyncio.wait_for(
                self._read_semaphore.acquire(),
                timeout=self._read_pool_timeout_s,
            )
        except TimeoutError as exc:
            raise StorageError(
                "Timed out waiting for read-only connection pool",
                retryable=True,
                reason="read_pool_timeout",
            ) from exc

        conn: aiosqlite.Connection | None = None
        reusable = True
        tx_phase: Literal["idle", "starting", "in_tx", "ending"] = "idle"
        try:
            if self._closed:
                raise StorageError(
                    "SQLiteMemoryStore is closed",
                    retryable=False,
                    reason="store_closed",
                )
            if self._idle_readers:
                conn = self._idle_readers.pop()
            else:
                try:
                    conn = await self._open_reader_connection()
                except Exception as exc:
                    raise map_sqlite_error(exc, context=context) from exc

            tx_phase = "starting"
            await conn.execute("BEGIN DEFERRED")
            tx_phase = "in_tx"
            result = await fn(conn)
            tx_phase = "ending"
            await conn.execute("ROLLBACK")
            tx_phase = "idle"
            return result
        except asyncio.CancelledError:
            if conn is not None:
                if tx_phase == "starting":
                    reusable = False
                    self._schedule_discard_close(conn, None, attempt_rollback=True)
                elif tx_phase in ("in_tx", "ending"):
                    reusable = False
                    reusable = await self._rollback_or_discard(conn, is_writer=False)
            raise
        except LociMemError:
            if conn is not None and tx_phase in ("in_tx", "ending"):
                reusable = False
                reusable = await self._rollback_or_discard(conn, is_writer=False)
            raise
        except Exception as exc:
            if conn is not None:
                if tx_phase == "starting":
                    if not is_lock_error(exc):
                        reusable = False
                        self._schedule_discard_close(conn, None)
                elif tx_phase in ("in_tx", "ending"):
                    reusable = False
                    reusable = await self._rollback_or_discard(conn, is_writer=False)
            raise map_sqlite_error(exc, context=context) from exc
        finally:
            if conn is not None:
                if reusable and not self._closed:
                    self._idle_readers.append(conn)
                elif reusable and self._closed:
                    self._schedule_discard_close(conn, None)
            self._read_semaphore.release()

    async def append_source(self, source: SourceEvent) -> None:
        if not isinstance(source, SourceEvent):
            raise ValidationError(f"source must be a SourceEvent, got {type(source).__name__}")

        tier_int = TRUST_TIER_TO_INT[source.sender_trust_tier]
        whitelisted = source.role == "user" and tier_int > 0
        effective_state = (
            source.processed_state.value if whitelisted else ProcessedState.skipped.value
        )
        created_at_us = datetime_to_us(source.created_at)
        metadata_json = _encode_json(source.metadata)
        content_tokens = tokenize_for_index(source.content) if whitelisted else ""

        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO sources (
                    source_id, tenant_id, scope_id, sender_id, sender_name_snapshot,
                    sender_trust_tier, role, content, metadata_json, processed_state, created_at_us
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source.source_id,
                    source.tenant_id,
                    source.scope_id,
                    source.sender_id,
                    source.sender_name_snapshot,
                    tier_int,
                    source.role,
                    source.content,
                    metadata_json,
                    effective_state,
                    created_at_us,
                ),
            )
            if whitelisted:
                async with conn.execute(
                    """
                    INSERT INTO sources_fts (source_id, tenant_id, scope_id, content_tokens)
                    VALUES (?, ?, ?, ?)
                    """,
                    (source.source_id, source.tenant_id, source.scope_id, content_tokens),
                ) as cur:
                    fts_rowid = cur.lastrowid
                await conn.execute(
                    """
                    INSERT INTO sources_fts_map (source_id, tenant_id, scope_id, fts_rowid)
                    VALUES (?, ?, ?, ?)
                    """,
                    (source.source_id, source.tenant_id, source.scope_id, fts_rowid),
                )

        await self._run_write(_op, context="append_source")

    async def get_artifact(
        self,
        scope_filter: ScopeFilter,
        artifact_id: str,
    ) -> ArtifactState | None:
        norm = normalize_scope_filter(scope_filter)
        validate_uuidv7(artifact_id)

        async def _op(conn: aiosqlite.Connection) -> ArtifactState | None:
            async with conn.execute(
                f"""
                SELECT {_ARTIFACT_COLUMNS}
                FROM artifacts
                WHERE artifact_id = ? AND tenant_id = ?
                """,
                (artifact_id, norm.tenant_id),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                return None

            scope_id = str(row[2])
            if not norm.matches_scope(scope_id):
                return None

            async with conn.execute(
                """
                SELECT DISTINCT origin_sender_id
                FROM artifact_lineage
                WHERE tenant_id = ? AND scope_id = ? AND artifact_id = ?
                ORDER BY origin_sender_id COLLATE BINARY ASC
                """,
                (norm.tenant_id, scope_id, artifact_id),
            ) as lcur:
                sender_rows = await lcur.fetchall()
            if not sender_rows:
                raise StorageError(
                    f"Artifact {artifact_id} has no artifact_lineage rows",
                    retryable=False,
                    reason="missing_artifact_lineage",
                )

            artifact = _row_to_artifact(row)
            try:
                return ArtifactState(
                    artifact=artifact,
                    origin_sender_ids=tuple(str(r[0]) for r in sender_rows),
                )
            except (ValidationError, ValueError):
                raise StorageError(
                    "Corrupted persisted artifact_lineage row",
                    retryable=False,
                    reason="corrupted_row",
                ) from None

        return await self._run_read(_op, context="get_artifact")

    async def count_recent_writes(
        self,
        scope_filter: ScopeFilter,
        origin_sender_id: str,
        since: datetime,
        trust_tier: TrustTier | None = None,
    ) -> int:
        norm = normalize_scope_filter(scope_filter)
        validate_sender_id(origin_sender_id)
        since_us = datetime_to_us(since)

        tier_int: int | None = None
        if trust_tier is not None:
            if not isinstance(trust_tier, TrustTier):
                try:
                    trust_tier = TrustTier(trust_tier)
                except ValueError as exc:
                    raise ValidationError(f"Invalid trust_tier: {trust_tier!r}") from exc
            tier_int = TRUST_TIER_TO_INT[trust_tier]

        arm_queries: list[str] = []
        params: list[Any] = []
        for arm_pred, arm_params in norm.scope_arms("l.scope_id"):
            tier_clause = " AND a.trust_tier = ?" if tier_int is not None else ""
            arm_queries.append(
                f"""
                SELECT a.artifact_id
                FROM artifact_lineage l
                CROSS JOIN artifacts a
                  ON a.tenant_id = l.tenant_id
                 AND a.scope_id = l.scope_id
                 AND a.artifact_id = l.artifact_id
                WHERE l.tenant_id = ?
                  AND {arm_pred}
                  AND l.origin_sender_id = ?
                  AND a.created_at_us >= ?
                  {tier_clause}
                """
            )
            params.append(norm.tenant_id)
            params.extend(arm_params)
            params.append(origin_sender_id)
            params.append(since_us)
            if tier_int is not None:
                params.append(tier_int)

        sql = f"SELECT COUNT(DISTINCT artifact_id) FROM ({' UNION ALL '.join(arm_queries)})"

        async def _op(conn: aiosqlite.Connection) -> int:
            async with conn.execute(sql, params) as cur:
                row = await cur.fetchone()
            return int(row[0]) if row is not None else 0

        return await self._run_read(_op, context="count_recent_writes")

    async def commit_artifacts(self, request: CommitArtifactsRequest) -> list[Artifact]:
        if not isinstance(request, CommitArtifactsRequest):
            raise ValidationError(
                f"request must be a CommitArtifactsRequest, got {type(request).__name__}"
            )

        # Precompute pure deterministic fields outside the write lock
        prepared_items: list[
            tuple[
                int,  # valid_from_us
                int,  # created_at_us
                int,  # trust_tier_int
                str,  # detail_json
                str,  # title_tokens
                str,  # summary_tokens
            ]
        ] = []
        for item in request.items:
            art = item.artifact
            prepared_items.append(
                (
                    datetime_to_us(art.valid_from),
                    datetime_to_us(art.created_at),
                    TRUST_TIER_TO_INT[art.trust_tier],
                    _encode_json(art.detail),
                    tokenize_for_index(art.title),
                    tokenize_for_index(art.summary),
                )
            )

        async def _op(conn: aiosqlite.Connection) -> list[Artifact]:
            # Verify lineages and zero-exception anti-laundering.
            for item, (_, _, art_tier_int, _, _, _) in zip(
                request.items, prepared_items, strict=True
            ):
                min_origin_tier = 3
                for lineage in item.lineages:
                    origin_tier_int = TRUST_TIER_TO_INT[lineage.origin_trust_tier]
                    if origin_tier_int < min_origin_tier:
                        min_origin_tier = origin_tier_int
                    if lineage.source_id is not None:
                        async with conn.execute(
                            """
                            SELECT scope_id, sender_id, sender_trust_tier, role
                            FROM sources
                            WHERE tenant_id = ? AND source_id = ?
                            """,
                            (request.tenant_id, lineage.source_id),
                        ) as scur:
                            srow = await scur.fetchone()
                        if srow is None:
                            raise ValidationError(
                                f"Referenced source_id does not exist in tenant: "
                                f"{lineage.source_id!r}"
                            )
                        src_scope, src_sender, src_tier, src_role = (
                            str(srow[0]),
                            str(srow[1]),
                            int(srow[2]),
                            str(srow[3]),
                        )
                        if src_scope != item.source_scope_id:
                            raise ValidationError(
                                f"Source scope_id mismatch for source_id {lineage.source_id!r}"
                            )
                        if src_role != "user" or src_tier <= 0:
                            raise ValidationError(
                                f"Source {lineage.source_id!r} is not a whitelisted user source"
                            )
                        if lineage.origin_sender_id != src_sender or origin_tier_int != src_tier:
                            raise ValidationError(
                                f"Lineage origin attribution does not match source "
                                f"{lineage.source_id!r}"
                            )
                if art_tier_int <= 0 or art_tier_int > min_origin_tier:
                    raise ValidationError(
                        "Zero-exception anti-laundering violated: "
                        "artifact.trust_tier exceeds min(origin_trust_tier)"
                    )

            # Validate all supersedes against pre-existing artifacts.
            for item, (_, art_created_us, _, _, _, _) in zip(
                request.items, prepared_items, strict=True
            ):
                art = item.artifact
                for target_id in item.supersedes:
                    async with conn.execute(
                        """
                        SELECT family, status, superseded_by, created_at_us
                        FROM artifacts
                        WHERE tenant_id = ? AND scope_id = ? AND artifact_id = ?
                        """,
                        (request.tenant_id, art.scope_id, target_id),
                    ) as tcur:
                        trow = await tcur.fetchone()
                    if trow is None:
                        raise NotFoundError(
                            f"Supersede target artifact_id not found in scope: {target_id!r}"
                        )
                    t_family, t_status, t_superseded_by, t_created_us = (
                        str(trow[0]),
                        str(trow[1]),
                        trow[2],
                        int(trow[3]),
                    )
                    if t_family != art.family:
                        raise ValidationError(
                            f"Supersede target family mismatch: {t_family!r} != {art.family!r}"
                        )
                    if art_created_us < t_created_us:
                        raise ValidationError(
                            "New artifact created_at must not precede superseded target created_at"
                        )
                    if t_status != ArtifactStatus.active.value or t_superseded_by is not None:
                        raise ConflictError(
                            f"Supersede target {target_id!r} is not active/unsuperseded"
                        )

            # Insert all new artifacts first so self-referencing FK is satisfied.
            for item, (
                valid_from_us,
                created_at_us,
                art_tier_int,
                detail_json,
                _,
                _,
            ) in zip(request.items, prepared_items, strict=True):
                art = item.artifact
                await conn.execute(
                    """
                    INSERT INTO artifacts (
                        artifact_id, tenant_id, scope_id, family, kind, title, summary,
                        detail_json, valid_from_us, superseded_by, confidence, strength,
                        last_accessed_at_us, status, decay_policy, trust_tier, created_at_us
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL, 'active', ?, ?, ?)
                    """,
                    (
                        art.artifact_id,
                        art.tenant_id,
                        art.scope_id,
                        art.family,
                        art.kind.value,
                        art.title,
                        art.summary,
                        detail_json,
                        valid_from_us,
                        art.confidence,
                        art.strength,
                        art.decay_policy.value,
                        art_tier_int,
                        created_at_us,
                    ),
                )

            # Update superseded_by edges atomically.
            for item in request.items:
                art = item.artifact
                for target_id in item.supersedes:
                    async with conn.execute(
                        """
                        UPDATE artifacts
                        SET superseded_by = ?
                        WHERE tenant_id = ?
                          AND scope_id = ?
                          AND artifact_id = ?
                          AND status = 'active'
                          AND superseded_by IS NULL
                        """,
                        (art.artifact_id, request.tenant_id, art.scope_id, target_id),
                    ) as ucur:
                        rc = ucur.rowcount
                    if rc != 1:
                        raise ConflictError(
                            f"Concurrent conflict superseding target artifact {target_id!r}"
                        )

            # Persist lineages, embeddings (with per-tenant dim check), and FTS5.
            checked_fp_dims: dict[str, int] = {}
            for item, (_, created_at_us, _, _, title_tokens, summary_tokens) in zip(
                request.items, prepared_items, strict=True
            ):
                art = item.artifact
                for lineage in item.lineages:
                    lineage_id = generate_uuidv7()
                    await conn.execute(
                        """
                        INSERT INTO artifact_lineage (
                            lineage_id, tenant_id, scope_id, artifact_id,
                            source_id, origin_sender_id, origin_trust_tier
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            lineage_id,
                            request.tenant_id,
                            art.scope_id,
                            art.artifact_id,
                            lineage.source_id,
                            lineage.origin_sender_id,
                            TRUST_TIER_TO_INT[lineage.origin_trust_tier],
                        ),
                    )

                if item.embedding is not None:
                    fp = item.embedding.embedding_fingerprint
                    vec_bytes = item.embedding.vector
                    vec_dim = len(vec_bytes) // 4
                    expected_dim = checked_fp_dims.get(fp)
                    if expected_dim is None:
                        async with conn.execute(
                            """
                            SELECT vector_dim
                            FROM artifact_embeddings
                            WHERE tenant_id = ? AND embedding_fingerprint = ?
                            LIMIT 1
                            """,
                            (request.tenant_id, fp),
                        ) as ecur:
                            erow = await ecur.fetchone()
                        expected_dim = int(erow[0]) if erow is not None else vec_dim
                        checked_fp_dims[fp] = expected_dim
                    if vec_dim != expected_dim:
                        raise ValidationError(
                            f"Embedding dimension mismatch for fingerprint {fp!r} in tenant "
                            f"{request.tenant_id!r}: expected {expected_dim}, got {vec_dim}"
                        )

                    await conn.execute(
                        """
                        INSERT INTO artifact_embeddings (
                            artifact_id, tenant_id, scope_id, embedding_fingerprint,
                            vector_dim, vector_blob, created_at_us
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            art.artifact_id,
                            request.tenant_id,
                            art.scope_id,
                            fp,
                            vec_dim,
                            vec_bytes,
                            created_at_us,
                        ),
                    )

                async with conn.execute(
                    """
                    INSERT INTO artifacts_fts (
                        artifact_id, tenant_id, scope_id, title_tokens, summary_tokens
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        art.artifact_id,
                        request.tenant_id,
                        art.scope_id,
                        title_tokens,
                        summary_tokens,
                    ),
                ) as fcur:
                    fts_rowid = fcur.lastrowid
                await conn.execute(
                    """
                    INSERT INTO artifacts_fts_map (artifact_id, tenant_id, scope_id, fts_rowid)
                    VALUES (?, ?, ?, ?)
                    """,
                    (art.artifact_id, request.tenant_id, art.scope_id, fts_rowid),
                )

            # Mark requested whitelisted user sources as processed.
            for src_id in request.mark_sources_processed:
                async with conn.execute(
                    """
                    SELECT role, sender_trust_tier
                    FROM sources
                    WHERE tenant_id = ? AND source_id = ?
                    """,
                    (request.tenant_id, src_id),
                ) as mcur:
                    mrow = await mcur.fetchone()
                if mrow is None or str(mrow[0]) != "user" or int(mrow[1]) <= 0:
                    raise ValidationError(
                        f"mark_sources_processed target is missing or not whitelisted: {src_id!r}"
                    )
                await conn.execute(
                    """
                    UPDATE sources
                    SET processed_state = 'processed'
                    WHERE tenant_id = ? AND source_id = ?
                    """,
                    (request.tenant_id, src_id),
                )

            return [item.artifact for item in request.items]

        return await self._run_write(_op, context="commit_artifacts")

    async def get_evidence(
        self,
        scope_filter: ScopeFilter,
        ref: str,
    ) -> EvidenceRecord | None:
        norm = normalize_scope_filter(scope_filter)
        try:
            record_kind, parsed_family, target_id = parse_ref(ref)
        except ValidationError:
            return None

        async def _op(conn: aiosqlite.Connection) -> EvidenceRecord | None:
            if record_kind == "source":
                async with conn.execute(
                    f"""
                    SELECT {_SOURCE_COLUMNS}
                    FROM sources
                    WHERE source_id = ?
                      AND tenant_id = ?
                      AND role = 'user'
                      AND sender_trust_tier > 0
                    """,
                    (target_id, norm.tenant_id),
                ) as scur:
                    srow = await scur.fetchone()
                if srow is None or not norm.matches_scope(str(srow[2])):
                    return None
                src = _row_to_source(srow)
                try:
                    return EvidenceRecord(
                        record_type="source",
                        ref=ref,
                        scope_id=src.scope_id,
                        family=None,
                        artifact_kind=None,
                        trust_tier=src.sender_trust_tier,  # type: ignore[arg-type]
                        origin_sender_ids=(src.sender_id,),
                        status=None,
                        valid_from=None,
                        superseded_by=None,
                        created_at=src.created_at,
                        detail=None,
                        sources=[src],
                    )
                except (ValidationError, ValueError):
                    raise StorageError(
                        "Corrupted persisted source evidence row",
                        retryable=False,
                        reason="corrupted_row",
                    ) from None

            # record_kind == "artifact"
            async with conn.execute(
                f"""
                SELECT {_ARTIFACT_COLUMNS}
                FROM artifacts
                WHERE artifact_id = ? AND tenant_id = ? AND family = ?
                """,
                (target_id, norm.tenant_id, parsed_family),
            ) as acur:
                arow = await acur.fetchone()
            if arow is None or not norm.matches_scope(str(arow[2])):
                return None

            art = _row_to_artifact(arow)
            async with conn.execute(
                """
                SELECT source_id, origin_sender_id
                FROM artifact_lineage
                WHERE tenant_id = ? AND scope_id = ? AND artifact_id = ?
                """,
                (norm.tenant_id, art.scope_id, art.artifact_id),
            ) as lcur:
                lineage_rows = await lcur.fetchall()
            if not lineage_rows:
                raise StorageError(
                    f"Artifact {art.artifact_id} has no artifact_lineage rows",
                    retryable=False,
                    reason="missing_artifact_lineage",
                )

            origin_sender_ids = tuple(sorted({str(r[1]) for r in lineage_rows}))
            source_ids = sorted({str(r[0]) for r in lineage_rows if r[0] is not None})

            sources: list[SourceEvent] = []
            for chunk in _iter_chunks(source_ids):
                placeholders = ", ".join("?" for _ in chunk)
                async with conn.execute(
                    f"""
                    SELECT {_SOURCE_COLUMNS}
                    FROM sources
                    WHERE tenant_id = ?
                      AND source_id IN ({placeholders})
                      AND role = 'user'
                      AND sender_trust_tier > 0
                    """,
                    [norm.tenant_id, *chunk],
                ) as scur:
                    srows = await scur.fetchall()
                for srow in srows:
                    if norm.matches_scope(str(srow[2])):
                        sources.append(_row_to_source(srow))

            sources.sort(key=lambda s: (s.created_at, s.source_id))

            try:
                return EvidenceRecord(
                    record_type="artifact",
                    ref=ref,
                    scope_id=art.scope_id,
                    family=art.family,
                    artifact_kind=art.kind,
                    trust_tier=art.trust_tier,
                    origin_sender_ids=origin_sender_ids,
                    status=art.status,
                    valid_from=art.valid_from,
                    superseded_by=art.superseded_by,
                    created_at=art.created_at,
                    detail=art.detail,
                    sources=sources,
                )
            except (ValidationError, ValueError):
                raise StorageError(
                    "Corrupted persisted artifact evidence row",
                    retryable=False,
                    reason="corrupted_row",
                ) from None

        return await self._run_read(_op, context="get_evidence")

    async def record_explicit_access(self, request: ExplicitAccessRequest) -> None:
        if not isinstance(request, ExplicitAccessRequest):
            raise ValidationError(
                f"request must be an ExplicitAccessRequest, got {type(request).__name__}"
            )
        accessed_at_us = datetime_to_us(request.accessed_at)
        if request.max_strength is None:
            strength_expr = "strength + ?"
            strength_params: tuple[float, ...] = (request.strength_delta,)
        else:
            strength_expr = "CASE WHEN strength >= ? THEN strength ELSE MIN(strength + ?, ?) END"
            strength_params = (
                request.max_strength,
                request.strength_delta,
                request.max_strength,
            )

        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                f"""
                UPDATE artifacts
                SET last_accessed_at_us = CASE
                        WHEN last_accessed_at_us IS NULL OR ? > last_accessed_at_us THEN ?
                        ELSE last_accessed_at_us
                    END,
                    strength = {strength_expr}
                WHERE tenant_id = ?
                  AND scope_id = ?
                  AND artifact_id = ?
                  AND status = 'active'
                  AND superseded_by IS NULL
                """,
                (
                    accessed_at_us,
                    accessed_at_us,
                    *strength_params,
                    request.tenant_id,
                    request.scope_id,
                    request.artifact_id,
                ),
            )

        await self._run_write(_op, context="record_explicit_access")

    async def _transition_artifact_status(
        self,
        tenant_id: str,
        scope_id: str,
        artifact_id: str,
        *,
        from_status: ArtifactStatus,
        to_status: ArtifactStatus,
        action: str,
    ) -> Artifact:
        validate_tenant_id(tenant_id)
        validate_scope_id(scope_id)
        validate_uuidv7(artifact_id)

        async def _op(conn: aiosqlite.Connection) -> Artifact:
            async with conn.execute(
                f"""
                SELECT {_ARTIFACT_COLUMNS}
                FROM artifacts
                WHERE tenant_id = ? AND scope_id = ? AND artifact_id = ?
                """,
                (tenant_id, scope_id, artifact_id),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                raise NotFoundError(f"Artifact not found in scope: {artifact_id!r}")

            if str(row[13]) != from_status.value or row[9] is not None:
                raise ConflictError(
                    f"Artifact {artifact_id!r} cannot be {action} (status={row[13]!r}, "
                    f"superseded_by={row[9]!r})"
                )

            async with conn.execute(
                """
                UPDATE artifacts
                SET status = ?
                WHERE tenant_id = ?
                  AND scope_id = ?
                  AND artifact_id = ?
                  AND status = ?
                  AND superseded_by IS NULL
                """,
                (to_status.value, tenant_id, scope_id, artifact_id, from_status.value),
            ) as ucur:
                rc = ucur.rowcount
            if rc != 1:
                raise ConflictError(
                    f"Concurrent state conflict transitioning artifact {artifact_id!r}"
                )

            return _row_to_artifact(row).model_copy(update={"status": to_status})

        return await self._run_write(_op, context=f"{action}_artifact")

    async def retire_artifact(
        self,
        tenant_id: str,
        scope_id: str,
        artifact_id: str,
    ) -> Artifact:
        return await self._transition_artifact_status(
            tenant_id,
            scope_id,
            artifact_id,
            from_status=ArtifactStatus.active,
            to_status=ArtifactStatus.retired,
            action="retired",
        )

    async def list_pending_sources(
        self,
        tenant_id: str,
        limit: int,
        scope_id: str | None = None,
    ) -> list[SourceEvent]:
        validate_tenant_id(tenant_id)
        _require_positive_int(limit, "limit")
        params: list[Any] = [tenant_id]
        scope_clause = ""
        if scope_id is not None:
            validate_scope_id(scope_id)
            scope_clause = "AND scope_id = ?"
            params.append(scope_id)
        params.append(limit)

        async def _op(conn: aiosqlite.Connection) -> list[SourceEvent]:
            async with conn.execute(
                f"""
                SELECT {_SOURCE_COLUMNS}
                FROM sources
                WHERE tenant_id = ?
                  {scope_clause}
                  AND processed_state = 'pending'
                  AND role = 'user'
                  AND sender_trust_tier > 0
                ORDER BY created_at_us ASC, source_id COLLATE BINARY ASC
                LIMIT ?
                """,
                params,
            ) as cur:
                rows = await cur.fetchall()
            return [_row_to_source(r) for r in rows]

        return await self._run_read(_op, context="list_pending_sources")

    async def update_source_state(self, request: UpdateSourceStateRequest) -> None:
        if not isinstance(request, UpdateSourceStateRequest):
            raise ValidationError(
                f"request must be an UpdateSourceStateRequest, got {type(request).__name__}"
            )

        async def _op(conn: aiosqlite.Connection) -> None:
            async with conn.execute(
                """
                SELECT role, sender_trust_tier
                FROM sources
                WHERE tenant_id = ? AND scope_id = ? AND source_id = ?
                """,
                (request.tenant_id, request.scope_id, request.source_id),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                # Target was concurrently purged: safe no-op per contract.
                return

            role, tier_int = str(row[0]), int(row[1])
            if (role == "assistant" or tier_int == 0) and (
                request.processed_state != ProcessedState.skipped
            ):
                raise ValidationError(
                    "Cannot transition assistant or untrusted source out of 'skipped'"
                )

            await conn.execute(
                """
                UPDATE sources
                SET processed_state = ?
                WHERE tenant_id = ? AND scope_id = ? AND source_id = ?
                """,
                (
                    request.processed_state.value,
                    request.tenant_id,
                    request.scope_id,
                    request.source_id,
                ),
            )

        await self._run_write(_op, context="update_source_state")

    async def restore_artifact(
        self,
        tenant_id: str,
        scope_id: str,
        artifact_id: str,
    ) -> Artifact:
        return await self._transition_artifact_status(
            tenant_id,
            scope_id,
            artifact_id,
            from_status=ArtifactStatus.retired,
            to_status=ArtifactStatus.active,
            action="restored",
        )

    async def prune_unreferenced_sources(
        self,
        tenant_id: str,
        scope_id: str,
        older_than: datetime,
    ) -> int:
        validate_tenant_id(tenant_id)
        validate_scope_id(scope_id)
        older_than_us = datetime_to_us(older_than)

        async def _op(conn: aiosqlite.Connection) -> int:
            async with conn.execute(
                """
                SELECT s.source_id
                FROM sources s
                WHERE s.tenant_id = ?
                  AND s.scope_id = ?
                  AND s.processed_state IN ('skipped', 'processed', 'failed')
                  AND s.created_at_us < ?
                  AND NOT EXISTS (
                      SELECT 1
                      FROM artifact_lineage l
                      WHERE l.tenant_id = s.tenant_id
                        AND l.source_id = s.source_id
                  )
                """,
                (tenant_id, scope_id, older_than_us),
            ) as cur:
                rows = await cur.fetchall()
            source_ids = [str(r[0]) for r in rows]
            if not source_ids:
                return 0

            deleted_total = 0
            for chunk in _iter_chunks(source_ids):
                placeholders = ", ".join("?" for _ in chunk)
                params = [tenant_id, scope_id, *chunk]
                await conn.execute(
                    f"""
                    DELETE FROM sources_fts
                    WHERE rowid IN (
                        SELECT fts_rowid
                        FROM sources_fts_map
                        WHERE tenant_id = ? AND scope_id = ? AND source_id IN ({placeholders})
                    )
                    """,
                    params,
                )
                await conn.execute(
                    f"""
                    DELETE FROM sources_fts_map
                    WHERE tenant_id = ? AND scope_id = ? AND source_id IN ({placeholders})
                    """,
                    params,
                )
                async with conn.execute(
                    f"""
                    DELETE FROM sources
                    WHERE tenant_id = ? AND scope_id = ? AND source_id IN ({placeholders})
                    """,
                    params,
                ) as dcur:
                    deleted_total += dcur.rowcount
            return deleted_total

        return await self._run_write(_op, context="prune_unreferenced_sources")

    async def purge_scopes(self, scope_filter: ScopeFilter) -> int:
        norm = normalize_scope_filter(scope_filter)
        arms = norm.scope_arms("scope_id")
        arms_p = norm.scope_arms("p.scope_id")
        lineage_in_pred, lineage_in_params = norm.combined_predicate("l.scope_id")

        # Build UNION ALL query over sources inside scope_filter to check external lineage refs
        src_union_parts: list[str] = []
        src_union_params: list[Any] = []
        for arm_pred, arm_params in arms:
            src_union_parts.append(
                f"SELECT tenant_id, source_id FROM sources WHERE tenant_id = ? AND {arm_pred}"
            )
            src_union_params.append(norm.tenant_id)
            src_union_params.extend(arm_params)

        guard_sql = f"""
            SELECT 1
            FROM ({" UNION ALL ".join(src_union_parts)}) AS s
            CROSS JOIN artifact_lineage l
              ON l.tenant_id = s.tenant_id
             AND l.source_id = s.source_id
            WHERE NOT ({lineage_in_pred})
            LIMIT 1
        """
        guard_params = [*src_union_params, *lineage_in_params]

        async def _op(conn: aiosqlite.Connection) -> int:
            # Guard: reject incomplete ScopeFilter leaving external lineage references dangling
            async with conn.execute(guard_sql, guard_params) as gcur:
                if await gcur.fetchone() is not None:
                    raise ValidationError(
                        "Incomplete ScopeFilter: surviving artifact_lineage outside purge boundary "
                        "references sources inside purge boundary"
                    )

            # Child-to-parent hard delete (child deletes join parent unique scope indexes):
            # Delete FTS rows before their map rows for artifacts, then sources.
            for fts_table, map_table, parent_table, id_col in (
                ("artifacts_fts", "artifacts_fts_map", "artifacts", "artifact_id"),
                ("sources_fts", "sources_fts_map", "sources", "source_id"),
            ):
                for arm_pred_p, arm_params in arms_p:
                    await conn.execute(
                        f"""
                        DELETE FROM {fts_table}
                        WHERE rowid IN (
                            SELECT m.fts_rowid
                            FROM {parent_table} p
                            JOIN {map_table} m ON m.{id_col} = p.{id_col}
                            WHERE p.tenant_id = ? AND {arm_pred_p}
                        )
                        """,
                        [norm.tenant_id, *arm_params],
                    )
                for arm_pred, arm_params in arms:
                    await conn.execute(
                        f"""
                        DELETE FROM {map_table}
                        WHERE {id_col} IN (
                            SELECT {id_col}
                            FROM {parent_table}
                            WHERE tenant_id = ? AND {arm_pred}
                        )
                        """,
                        [norm.tenant_id, *arm_params],
                    )

            # Delete artifact embeddings and lineage before parent tables.
            for arm_pred, arm_params in arms:
                await conn.execute(
                    f"""
                    DELETE FROM artifact_embeddings
                    WHERE artifact_id IN (
                        SELECT artifact_id
                        FROM artifacts
                        WHERE tenant_id = ? AND {arm_pred}
                    )
                    """,
                    [norm.tenant_id, *arm_params],
                )
            for arm_pred, arm_params in arms:
                await conn.execute(
                    f"""
                    DELETE FROM artifact_lineage
                    WHERE tenant_id = ?
                      AND artifact_id IN (
                          SELECT artifact_id
                          FROM artifacts
                          WHERE tenant_id = ? AND {arm_pred}
                      )
                    """,
                    [norm.tenant_id, norm.tenant_id, *arm_params],
                )
            # Delete artifacts (disjoint arms keep full scopes together for self-FK), then sources.
            deleted_total = 0
            for table in ("artifacts", "sources"):
                for arm_pred, arm_params in arms:
                    async with conn.execute(
                        f"DELETE FROM {table} WHERE tenant_id = ? AND {arm_pred}",
                        [norm.tenant_id, *arm_params],
                    ) as dcur:
                        deleted_total += dcur.rowcount

            return deleted_total

        return await self._run_write(_op, context="purge_scopes")

    async def search(self, request: SearchRequest) -> SearchResponse:
        if not isinstance(request, SearchRequest):
            raise ValidationError(f"request must be a SearchRequest, got {type(request).__name__}")

        t_start = time.perf_counter()
        norm = normalize_scope_filter(request.scope_filter)
        now_us = datetime_to_us(request.now)
        fts_match_expr = build_fts_match_query(request.query)

        if fts_match_expr is None and request.query_embedding is None:
            total_ms = max(0.0, (time.perf_counter() - t_start) * 1000.0)
            return SearchResponse(
                hits=[],
                total_candidates=0,
                capped_hits=0,
                latencies_ms={"total_ms": total_ms},
            )

        families = tuple(dict.fromkeys(request.families)) if request.families is not None else None
        family_clause, family_params = _family_predicate(families)
        query_emb = request.query_embedding
        query_fp = query_emb.embedding_fingerprint if query_emb is not None else None
        query_vec_bytes = query_emb.vector if query_emb is not None else None
        query_dim = len(query_vec_bytes) // 4 if query_vec_bytes is not None else 0

        # Execute all SQL reads inside a single short WAL snapshot.
        t_db_start = time.perf_counter()

        async def _snapshot_read(
            conn: aiosqlite.Connection,
        ) -> tuple[
            list[Any],
            list[Any],
            list[Any],
            list[Any],
        ]:
            lexical_rows: list[Any] = []
            vector_rows: list[Any] = []
            source_rows: list[Any] = []
            lineage_rows: list[Any] = []

            scope_pred_a, scope_params_a = norm.combined_predicate("a.scope_id")

            # Lexical artifact candidates (pre-filter FTS5 UNINDEXED tenant/scope before PK join).
            if fts_match_expr is not None:
                scope_pred_af, scope_params_af = norm.combined_predicate("artifacts_fts.scope_id")
                async with conn.execute(
                    f"""
                    SELECT {_ARTIFACT_CANDIDATE_COLUMNS},
                           bm25(artifacts_fts, 0.0, 0.0, 0.0, ?, ?) AS raw_bm25
                    FROM artifacts_fts
                    JOIN artifacts a ON a.artifact_id = artifacts_fts.artifact_id
                    WHERE artifacts_fts MATCH ?
                      AND artifacts_fts.tenant_id = ?
                      AND {scope_pred_af}
                      AND a.tenant_id = ?
                      AND a.status = 'active'
                      AND a.superseded_by IS NULL
                      AND {scope_pred_a}
                      {family_clause}
                    """,
                    [
                        TITLE_BM25_WEIGHT,
                        SUMMARY_BM25_WEIGHT,
                        fts_match_expr,
                        norm.tenant_id,
                        *scope_params_af,
                        norm.tenant_id,
                        *scope_params_a,
                        *family_params,
                    ],
                ) as lcur:
                    lexical_rows = list(await lcur.fetchall())

            # Vector artifact candidates (UNION ALL via idx_artifacts_active_scope).
            if query_fp is not None:
                vec_sql, vec_params = self._build_active_vector_query(
                    norm=norm,
                    family_clause=family_clause,
                    family_params=family_params,
                    embedding_fingerprint=query_fp,
                    vector_dim=query_dim,
                )
                async with conn.execute(vec_sql, vec_params) as vcur:
                    vector_rows = list(await vcur.fetchall())

            # Lexical whitelisted source fallback (never filtered by families).
            if request.include_sources and fts_match_expr is not None:
                scope_pred_s, scope_params_s = norm.combined_predicate("s.scope_id")
                scope_pred_sf, scope_params_sf = norm.combined_predicate("sources_fts.scope_id")
                async with conn.execute(
                    f"""
                    SELECT s.source_id, s.scope_id, s.sender_id, s.sender_trust_tier,
                           s.content, s.created_at_us,
                           bm25(sources_fts, 0.0, 0.0, 0.0, 1.0) AS raw_bm25
                    FROM sources_fts
                    JOIN sources s ON s.source_id = sources_fts.source_id
                    WHERE sources_fts MATCH ?
                      AND sources_fts.tenant_id = ?
                      AND {scope_pred_sf}
                      AND s.tenant_id = ?
                      AND s.role = 'user'
                      AND s.sender_trust_tier > 0
                      AND {scope_pred_s}
                    """,
                    [
                        fts_match_expr,
                        norm.tenant_id,
                        *scope_params_sf,
                        norm.tenant_id,
                        *scope_params_s,
                    ],
                ) as scur:
                    source_rows = list(await scur.fetchall())

            # Hydrate origin_sender_ids inside the same WAL snapshot.
            all_aids = list(dict.fromkeys(str(r[0]) for r in (*lexical_rows, *vector_rows)))
            for chunk in _iter_chunks(all_aids):
                placeholders = ", ".join("?" for _ in chunk)
                async with conn.execute(
                    f"""
                    SELECT artifact_id, origin_sender_id
                    FROM artifact_lineage
                    WHERE tenant_id = ? AND artifact_id IN ({placeholders})
                    """,
                    [norm.tenant_id, *chunk],
                ) as hcur:
                    lineage_rows.extend(await hcur.fetchall())

            return (lexical_rows, vector_rows, source_rows, lineage_rows)

        lexical_rows, vector_rows, source_rows, lineage_rows = await self._run_read(
            _snapshot_read, context="search"
        )
        db_read_ms = max(0.0, (time.perf_counter() - t_db_start) * 1000.0)

        # Offload chunked cosine dot products, scoring, capping, and lazy SearchHit hydration.
        hits, total_candidates, capped_hits, vector_ms, rank_ms = await asyncio.to_thread(
            rank_search_snapshot,
            lexical_rows=lexical_rows,
            vector_rows=vector_rows,
            source_rows=source_rows,
            lineage_rows=lineage_rows,
            query_vec_bytes=query_vec_bytes,
            query_dim=query_dim,
            now_us=now_us,
            limit=request.limit,
            max_per_sender=request.max_per_sender,
        )
        total_ms = max(0.0, (time.perf_counter() - t_start) * 1000.0)

        return SearchResponse(
            hits=hits,
            total_candidates=total_candidates,
            capped_hits=capped_hits,
            latencies_ms={
                "db_read_ms": db_read_ms,
                "vector_ms": vector_ms,
                "rank_ms": rank_ms,
                "total_ms": total_ms,
            },
        )

    @staticmethod
    def _build_active_vector_query(
        *,
        norm: NormalizedScopeFilter,
        family_clause: str,
        family_params: list[Any],
        embedding_fingerprint: str,
        vector_dim: int,
    ) -> tuple[str, list[Any]]:
        arm_queries: list[str] = []
        params: list[Any] = []
        for arm_pred, arm_params in norm.scope_arms("a.scope_id"):
            arm_queries.append(
                f"""
                SELECT {_ARTIFACT_CANDIDATE_COLUMNS}, e.vector_blob
                FROM artifacts a
                CROSS JOIN artifact_embeddings e
                  ON e.tenant_id = a.tenant_id
                 AND e.scope_id = a.scope_id
                 AND e.artifact_id = a.artifact_id
                WHERE a.tenant_id = ?
                  AND {arm_pred}
                  AND a.status = 'active'
                  AND a.superseded_by IS NULL
                  {family_clause}
                  AND e.embedding_fingerprint = ?
                  AND e.vector_dim = ?
                """
            )
            params.append(norm.tenant_id)
            params.extend(arm_params)
            params.extend(family_params)
            params.append(embedding_fingerprint)
            params.append(vector_dim)

        return (" UNION ALL ".join(arm_queries), params)
