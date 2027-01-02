"""One-time normalization of an explicitly supplied, standalone SQLite copy."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO

from fwrouter_api.core.paths import DEFAULT_PATHS
from fwrouter_api.db.schema_state import (
    _LEGACY_SCHEMA27_PROFILE_TABLES,
    _canonical_schema_contract,
    inspect_database_schema,
)

_SIDECARS = ("-wal", "-shm", "-journal")
_FILE_STAMP = ("st_dev", "st_ino", "st_mode", "st_uid", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns")


class Schema27NormalizationError(ValueError):
    """The error message is a fixed, safe CLI error code."""


def _offline_path(path: Path) -> Path:
    if ".." in path.parts:
        raise Schema27NormalizationError("DATABASE_NORMALIZATION_UNSAFE_DIRECTORY")
    path = Path(os.path.abspath(path))
    runtime_roots = [DEFAULT_PATHS.state_dir, DEFAULT_PATHS.run_dir, DEFAULT_PATHS.log_dir]
    for name in ("FWROUTER_STATE_DIR", "STATE_DIR"):
        if value := os.environ.get(name):
            runtime_roots.append(Path(value).resolve())
    if (path == Path(path.anchor) or path.name.endswith(_SIDECARS)
            or any(path.is_relative_to(root) for root in runtime_roots)):
        raise Schema27NormalizationError("DATABASE_NORMALIZATION_OFFLINE_PATH_REQUIRED")

    current = Path(path.anchor)
    for name in path.parent.parts[1:]:
        current /= name
        if not stat.S_ISDIR(current.lstat().st_mode):
            raise Schema27NormalizationError("DATABASE_NORMALIZATION_UNSAFE_DIRECTORY")
    parent = path.parent.lstat()
    if parent.st_uid != os.geteuid() or stat.S_IMODE(parent.st_mode) != 0o700:
        raise Schema27NormalizationError("DATABASE_NORMALIZATION_UNSAFE_DIRECTORY")
    return path


def _require_no_sidecars(path: Path) -> None:
    if any(os.path.lexists(f"{path}{suffix}") for suffix in _SIDECARS):
        raise Schema27NormalizationError("DATABASE_NORMALIZATION_SIDECARS_PRESENT")


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return tuple(getattr(info, field) for field in _FILE_STAMP)


def _open_private(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def _read_standalone_copy(
    path: Path, expected: tuple[int, ...], *, copy_to: BinaryIO | None = None,
) -> str:
    _require_no_sidecars(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if _stamp(os.fstat(descriptor)) != expected:
            raise Schema27NormalizationError("DATABASE_NORMALIZATION_SOURCE_CHANGED")
        header = stream.read(100)
        if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
            raise Schema27NormalizationError("DATABASE_NORMALIZATION_STANDALONE_COPY_REQUIRED")
        stream.seek(0)
        digest = hashlib.sha256()
        while block := stream.read(1024 * 1024):
            digest.update(block)
            if copy_to is not None:
                copy_to.write(block)
        if _stamp(os.fstat(descriptor)) != expected or _stamp(path.lstat()) != expected:
            raise Schema27NormalizationError("DATABASE_NORMALIZATION_SOURCE_CHANGED")
        _require_no_sidecars(path)
        return digest.hexdigest()


def _verify_checks(connection: sqlite3.Connection) -> None:
    if [row[0] for row in connection.execute("PRAGMA integrity_check")] != ["ok"]:
        raise Schema27NormalizationError("DATABASE_NORMALIZATION_INTEGRITY_FAILED")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise Schema27NormalizationError("DATABASE_NORMALIZATION_FOREIGN_KEY_FAILED")


def _identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _columns(connection: sqlite3.Connection, table: str) -> list[str]:
    return sorted(str(row["name"]) for row in connection.execute(f"PRAGMA table_info({table})"))


def _data_digest(connection: sqlite3.Connection, tables: list[str]) -> str:
    """Compare typed contents independent of DDL and column position."""
    digest = hashlib.sha256()
    for setting in ("user_version", "application_id", "encoding"):
        digest.update(repr((setting, connection.execute(f"PRAGMA {setting}").fetchone()[0])).encode())
    for name in [*tables, "sqlite_sequence"]:
        table = _identifier(name)
        columns = _columns(connection, table)
        digest.update(repr((name, columns)).encode())
        # Preserve raw TEXT bytes, including embedded NUL, and distinguish them
        # from BLOBs by hashing the storage class alongside each value.
        cells = ["_rowid_"]
        for column_name in columns:
            column = _identifier(column_name)
            cells.extend((
                f"typeof({column})",
                f"CASE WHEN typeof({column}) = 'text' THEN CAST({column} AS BLOB) ELSE {column} END",
            ))
        projection = ", ".join(cells)
        for row in connection.execute(f"SELECT {projection} FROM {table} ORDER BY _rowid_"):
            digest.update(repr(tuple(row)).encode() + b"\n")
    return digest.hexdigest()


def _rebuild_table(connection: sqlite3.Connection, name: str, canonical_sql: str) -> None:
    table = _identifier(name)
    replacement = _identifier(f"_schema27_normalization_{name}")
    indexes = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL ORDER BY name",
        (name,),
    ).fetchall()
    # Use the declarations from the reviewed canonical CREATE TABLE statement.
    body = canonical_sql.partition("(")[2]
    columns = ", ".join(["_rowid_", *map(_identifier, _columns(connection, table))])
    connection.execute(f"CREATE TABLE {replacement} ({body}")
    connection.execute(f"INSERT INTO {replacement} ({columns}) SELECT {columns} FROM {table}")
    connection.execute(f"DROP TABLE {table}")
    connection.execute(f"ALTER TABLE {replacement} RENAME TO {table}")
    for index in indexes:
        connection.execute(index["sql"])


def _normalize_candidate(candidate: Path, expected_profile: str | None) -> str:
    with closing(sqlite3.connect(candidate.as_uri() + "?mode=rw", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA trusted_schema=OFF")
        # Dropping a table during replacement must never trigger FK cascades.
        # Check the whole database before rebuilding and again after commit.
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("BEGIN EXCLUSIVE")
        _verify_checks(connection)
        schema = inspect_database_schema(connection, allow_legacy_schema27_profiles=True)
        profile = schema.get("compatibility_profile")
        if not schema["ok"] or profile not in _LEGACY_SCHEMA27_PROFILE_TABLES:
            raise Schema27NormalizationError("DATABASE_NORMALIZATION_HISTORICAL_PROFILE_REQUIRED")
        if expected_profile is not None and profile != expected_profile:
            raise Schema27NormalizationError("DATABASE_SCHEMA_COMPATIBILITY_PROFILE_MISMATCH")

        canonical = _canonical_schema_contract()[0]["table"]
        tables = sorted(canonical)
        data_before = _data_digest(connection, tables)
        for table in sorted(_LEGACY_SCHEMA27_PROFILE_TABLES[profile]):
            _rebuild_table(connection, table, canonical[table])
        connection.commit()

    # Reopen the on-disk result independently to verify the committed copy.
    with closing(sqlite3.connect(candidate.as_uri() + "?mode=ro", uri=True)) as result:
        result.row_factory = sqlite3.Row
        result.execute("PRAGMA trusted_schema=OFF")
        _verify_checks(result)
        if not inspect_database_schema(result)["ok"]:
            raise Schema27NormalizationError("DATABASE_NORMALIZATION_CANONICAL_SCHEMA_REQUIRED")
        if _data_digest(result, tables) != data_before:
            raise Schema27NormalizationError("DATABASE_NORMALIZATION_DATA_MISMATCH")
    return profile


def normalize_schema27_copy(
    source: Path, output: Path, *, expected_profile: str | None = None,
) -> dict[str, bool | str | int]:
    """Publish a validated standalone copy while keeping the rollback input intact."""
    source = _offline_path(source)
    output = _offline_path(output)
    if os.path.lexists(output):
        raise Schema27NormalizationError("DATABASE_NORMALIZATION_OUTPUT_EXISTS")
    _require_no_sidecars(output)
    source_info = source.lstat()
    if (not stat.S_ISREG(source_info.st_mode) or source_info.st_uid != os.geteuid()
            or stat.S_IMODE(source_info.st_mode) not in {0o400, 0o600} or source_info.st_nlink != 1):
        raise Schema27NormalizationError("DATABASE_NORMALIZATION_UNSAFE_SOURCE")
    source_stamp = _stamp(source_info)

    parent = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with TemporaryDirectory(prefix=".schema27-normalization-", dir=output.parent) as temp:
            candidate = Path(temp) / "database.sqlite"
            with open(candidate, "xb", opener=_open_private) as stream:
                source_sha256 = _read_standalone_copy(source, source_stamp, copy_to=stream)

            profile = _normalize_candidate(candidate, expected_profile)
            with candidate.open("rb") as stream:
                os.fsync(stream.fileno())
                output_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
            _require_no_sidecars(candidate)
            if _read_standalone_copy(source, source_stamp) != source_sha256:
                raise Schema27NormalizationError("DATABASE_NORMALIZATION_SOURCE_CHANGED")
            if not os.path.samestat(output.parent.lstat(), os.fstat(parent)):
                raise Schema27NormalizationError("DATABASE_NORMALIZATION_UNSAFE_DIRECTORY")
            _require_no_sidecars(output)
            try:
                os.link(candidate, output, follow_symlinks=False)
            except FileExistsError:
                raise Schema27NormalizationError("DATABASE_NORMALIZATION_OUTPUT_EXISTS") from None
            try:
                os.fsync(parent)
            except OSError:
                if os.path.samestat(candidate.lstat(), output.lstat()):
                    output.unlink()
                raise
    finally:
        os.close(parent)

    return {
        "ok": True,
        "status": "normalized",
        "compatibility_profile": profile,
        "target_schema": 27,
        "integrity": "ok",
        "foreign_key_violations": 0,
        "data_preserved": True,
        "source_unchanged": True,
        "source_sha256": source_sha256,
        "output_sha256": output_sha256,
    }
