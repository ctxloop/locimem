# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Cross-language SQLite Schema ABI, migrations, codecs, and error mapping."""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib import resources
from typing import Literal

import aiosqlite

from locimem.errors import (
    ConflictError,
    LociMemError,
    StorageError,
    ValidationError,
)
from locimem.identifiers import validate_utc_datetime
from locimem.models import TrustTier

_MIN_SQLITE_VERSION: tuple[int, int, int] = (3, 37, 0)
_MIN_TS_US: int = -62_135_596_800_000_000
_MAX_TS_US: int = 253_402_300_799_999_999
_UNIX_EPOCH: datetime = datetime(1970, 1, 1, tzinfo=UTC)

TRUST_TIER_TO_INT: dict[TrustTier, int] = {
    TrustTier.untrusted: 0,
    TrustTier.member: 1,
    TrustTier.scope_admin: 2,
    TrustTier.system: 3,
}

INT_TO_TRUST_TIER: dict[int, TrustTier] = {v: k for k, v in TRUST_TIER_TO_INT.items()}

_COMMON_PRAGMAS_SQL: str = (
    "PRAGMA foreign_keys = ON;\n"
    "PRAGMA temp_store = MEMORY;\n"
    "PRAGMA cache_size = -16000;\n"
    "PRAGMA trusted_schema = OFF;\n"
    "PRAGMA recursive_triggers = OFF;\n"
)

_BOOTSTRAP_MIGRATIONS_DDL: str = """\
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY
        CHECK (version >= 1),
    name TEXT NOT NULL
        CHECK (LENGTH(CAST(name AS BLOB)) BETWEEN 1 AND 128),
    checksum TEXT NOT NULL
        CHECK (LENGTH(CAST(checksum AS BLOB)) = 64),
    applied_at_us INTEGER NOT NULL
        CHECK (applied_at_us BETWEEN -62135596800000000 AND 253402300799999999)
) STRICT;"""


def _split_sql_statements(sql: str) -> tuple[str, ...]:
    """Split a SQL script into single statements for execution in an active transaction."""
    statements: list[str] = []
    buf: list[str] = []
    for line in sql.splitlines(keepends=True):
        buf.append(line)
        candidate = "".join(buf)
        if sqlite3.complete_statement(candidate):
            stripped = candidate.strip()
            if stripped:
                statements.append(stripped)
            buf.clear()
    leftover = "".join(buf).strip()
    if leftover and not all(
        not ln.strip() or ln.strip().startswith("--") for ln in leftover.splitlines()
    ):
        raise ValueError(f"Incomplete SQL statement in migration: {leftover[:80]!r}")
    return tuple(statements)


@dataclass(frozen=True, slots=True)
class _Migration:
    """Immutable forward SQL schema migration definition."""

    version: int
    name: str
    statements: tuple[str, ...]
    checksum: str


def _load_migration(version: int, name: str, filename: str) -> _Migration:
    sql = (
        resources.files("locimem.storage")
        .joinpath("_migrations", filename)
        .read_text(encoding="utf-8")
    )
    normalized = sql.replace("\r\n", "\n").replace("\r", "\n").strip()
    return _Migration(
        version=version,
        name=name,
        statements=_split_sql_statements(sql),
        checksum=hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
    )


_MIGRATIONS: tuple[_Migration, ...] = (
    _load_migration(1, "initial_schema", "0001_initial_schema.sql"),
)


def datetime_to_us(dt: datetime) -> int:
    """Convert timezone-aware UTC datetime to exact signed int64 microseconds."""
    delta = validate_utc_datetime(dt) - _UNIX_EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def us_to_datetime(ts_us: int) -> datetime:
    """Convert signed int64 microseconds since Unix epoch to UTC datetime."""
    if (
        not isinstance(ts_us, int)
        or isinstance(ts_us, bool)
        or not (_MIN_TS_US <= ts_us <= _MAX_TS_US)
    ):
        raise StorageError(
            f"Corrupted microsecond timestamp in database: {ts_us!r}",
            retryable=False,
            reason="corrupted_timestamp",
        )
    return _UNIX_EPOCH + timedelta(microseconds=ts_us)


async def verify_sqlite_runtime(conn: aiosqlite.Connection) -> None:
    """Verify minimum SQLite version (>= 3.37.0) and FTS5 availability."""
    if sqlite3.sqlite_version_info < _MIN_SQLITE_VERSION:
        raise StorageError(
            f"SQLite >= 3.37.0 is required, got {sqlite3.sqlite_version}",
            retryable=False,
            reason="sqlite_version_unsupported",
        )
    async with conn.execute(
        "SELECT 1 FROM pragma_module_list WHERE name = 'fts5' LIMIT 1"
    ) as cursor:
        if await cursor.fetchone() is None:
            raise StorageError(
                "SQLite FTS5 extension is required but unavailable",
                retryable=False,
                reason="sqlite_fts5_unavailable",
            )


async def configure_write_connection(
    conn: aiosqlite.Connection,
    *,
    busy_timeout_ms: int,
    synchronous: Literal["NORMAL", "FULL"],
) -> None:
    """Apply baseline PRAGMAs for the single writer connection."""
    await conn.executescript(
        f"PRAGMA busy_timeout = {busy_timeout_ms};\n"
        "PRAGMA journal_mode = WAL;\n"
        f"PRAGMA synchronous = {synchronous};\n"
        "PRAGMA wal_autocheckpoint = 1000;\n"
        f"{_COMMON_PRAGMAS_SQL}"
    )


async def configure_read_connection(
    conn: aiosqlite.Connection,
    *,
    busy_timeout_ms: int,
) -> None:
    """Apply baseline PRAGMAs for a read-only pool connection."""
    await conn.executescript(
        f"PRAGMA busy_timeout = {busy_timeout_ms};\n{_COMMON_PRAGMAS_SQL}PRAGMA query_only = ON;\n"
    )


async def apply_migrations(conn: aiosqlite.Connection) -> None:
    """Verify migration ledger + user_version and apply pending migrations atomically.

    Caller must invoke this inside an active BEGIN IMMEDIATE transaction.
    Uses current UTC time solely for the operational audit column
    ``schema_migrations.applied_at_us``.
    """
    await conn.execute(_BOOTSTRAP_MIGRATIONS_DDL)

    async with conn.execute(
        "SELECT version, name, checksum FROM schema_migrations ORDER BY version ASC"
    ) as cursor:
        applied_rows = list(await cursor.fetchall())

    async with conn.execute("PRAGMA user_version") as uv_cursor:
        uv_row = await uv_cursor.fetchone()
    user_version = int(uv_row[0]) if uv_row is not None else -1

    applied_count = len(applied_rows)
    max_version = len(_MIGRATIONS)

    if user_version > max_version or applied_count > max_version:
        raise StorageError(
            f"Database schema version ({user_version}/{applied_count}) exceeds "
            f"supported version ({max_version})",
            retryable=False,
            reason="schema_version_too_new",
        )

    if user_version != applied_count:
        raise StorageError(
            f"PRAGMA user_version ({user_version}) does not match "
            f"schema_migrations count ({applied_count})",
            retryable=False,
            reason="schema_version_mismatch",
        )

    for expected_version, row in enumerate(applied_rows, start=1):
        row_version, row_name, row_checksum = int(row[0]), str(row[1]), str(row[2])
        if row_version != expected_version:
            raise StorageError(
                f"Schema migration version gap: expected {expected_version}, got {row_version}",
                retryable=False,
                reason="schema_version_gap",
            )
        expected = _MIGRATIONS[expected_version - 1]
        if row_name != expected.name or row_checksum != expected.checksum:
            raise StorageError(
                f"Schema migration checksum/name mismatch at version {expected_version}",
                retryable=False,
                reason="schema_checksum_mismatch",
            )

    if applied_count < max_version:
        # Operational audit timestamp only (outside injected business Clock).
        applied_at_us = datetime_to_us(datetime.now(UTC))
        for migration in _MIGRATIONS[applied_count:]:
            for stmt in migration.statements:
                await conn.execute(stmt)
            await conn.execute(
                "INSERT INTO schema_migrations (version, name, checksum, applied_at_us) "
                "VALUES (?, ?, ?, ?)",
                (migration.version, migration.name, migration.checksum, applied_at_us),
            )
            await conn.execute(f"PRAGMA user_version = {migration.version}")


def is_lock_error(exc: Exception) -> bool:
    """Return True if exc is a SQLite BUSY/LOCKED error on a healthy connection."""
    raw_code = getattr(exc, "sqlite_errorcode", None)
    return isinstance(raw_code, int) and (raw_code & 0xFF) in (
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    )


def map_sqlite_error(exc: Exception, *, context: str = "") -> LociMemError:
    """Deterministically map sqlite3/aiosqlite errors by numeric sqlite_errorcode."""
    if isinstance(exc, LociMemError):
        return exc

    raw_code = getattr(exc, "sqlite_errorcode", None)
    code: int | None = raw_code if isinstance(raw_code, int) else None
    msg = str(exc)

    if code is not None:
        if code == sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY:
            return ConflictError(f"Primary key conflict ({code}): {msg}")
        if code == sqlite3.SQLITE_CONSTRAINT_UNIQUE:
            if (
                context == "artifact_lineage"
                or "artifact_lineage" in msg
                or "uq_artifact_lineage" in msg
            ):
                return ValidationError(f"Duplicate artifact lineage constraint ({code}): {msg}")
            return ConflictError(f"Unique constraint conflict ({code}): {msg}")

        primary = code & 0xFF
        if primary == sqlite3.SQLITE_CONSTRAINT:
            return ValidationError(f"SQLite constraint violation ({code}): {msg}")
        if primary in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_PROTOCOL):
            return StorageError(
                f"SQLite transient lock error ({code}): {msg}",
                retryable=True,
                reason=f"sqlite_{primary}_{code}",
            )
        return StorageError(
            f"SQLite error ({code}): {msg}",
            retryable=False,
            reason=f"sqlite_{primary}_{code}",
        )

    lower_msg = msg.lower()
    if (isinstance(exc, ValueError) and "no active connection" in lower_msg) or (
        isinstance(exc, sqlite3.ProgrammingError) and "closed database" in lower_msg
    ):
        return StorageError(
            f"SQLite connection lost: {msg}",
            retryable=True,
            reason="sqlite_connection_lost",
        )

    return StorageError(
        f"Unexpected SQLite storage failure: {msg}",
        retryable=False,
        reason="sqlite_unexpected_error",
    )
