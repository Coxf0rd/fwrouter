from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import pytest

from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import (
    connect, initialize_database, inspect_existing_database_schema,
)
from fwrouter_api.db import connection as db_connection
from fwrouter_api.db.schema_state import EXPECTED_SCHEMA_VERSION


def _retarget(monkeypatch: pytest.MonkeyPatch, root: Path) -> Path:
    monkeypatch.setenv("FWROUTER_STATE_DIR", str(root))
    get_settings.cache_clear()
    return get_settings().paths.db_path






@pytest.mark.no_database_autoinit
def test_explicit_initialization_publishes_complete_current_schema(monkeypatch, tmp_path: Path) -> None:
    path = _retarget(monkeypatch, tmp_path / "state")
    assert not path.exists()

    state = initialize_database()

    assert state["ok"] is True
    assert state["actual_schema_version"] == EXPECTED_SCHEMA_VERSION
    assert path.is_file()
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        assert len(tables) == 46, sorted(tables)
        assert "external_connection_migrations" in tables


@pytest.mark.no_database_autoinit
def test_existing_current_database_is_observed_without_reseeding_or_rewriting(monkeypatch, tmp_path: Path) -> None:
    path = _retarget(monkeypatch, tmp_path / "state")
    assert initialize_database()["ok"] is True
    with sqlite3.connect(path) as connection:
        connection.execute("DELETE FROM settings WHERE key='vpn_auto_priority'")
        connection.execute("INSERT INTO settings(key, value_json) VALUES ('test-owned-row', '{\"v\":1}')")
        connection.commit()
    before = hashlib.sha256(path.read_bytes()).hexdigest()

    state = initialize_database()

    assert state["ok"] is True
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT 1 FROM settings WHERE key='vpn_auto_priority'").fetchone() is None
        assert connection.execute("SELECT value_json FROM settings WHERE key='test-owned-row'").fetchone()[0] == '{"v":1}'


@pytest.mark.no_database_autoinit
def test_initialization_rejects_existing_foreign_key_violation_without_repair(monkeypatch, tmp_path: Path) -> None:
    path = _retarget(monkeypatch, tmp_path / "state")
    assert initialize_database()["ok"] is True
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            "INSERT INTO subscription_profile_snapshots(token, nodes_json) VALUES ('missing-client', '[]')"
        )
        connection.commit()
    before = hashlib.sha256(path.read_bytes()).hexdigest()

    state = initialize_database()

    assert state["ok"] is False
    assert any(problem["code"] == "DATABASE_FOREIGN_KEY_CHECK_FAILED" for problem in state["problems"])
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


@pytest.mark.no_database_autoinit
@pytest.mark.parametrize("foreign_key_violation", [False, True])
def test_fresh_initialization_race_validates_winner_without_replacing_it(
    monkeypatch, tmp_path: Path, foreign_key_violation: bool,
) -> None:
    winner_root = tmp_path / "winner"
    winner_path = _retarget(monkeypatch, winner_root)
    assert initialize_database()["ok"] is True
    with sqlite3.connect(winner_path) as winner:
        winner.execute("INSERT INTO settings(key, value_json) VALUES ('race-winner', '{\"v\":7}')")
        if foreign_key_violation:
            winner.execute("PRAGMA foreign_keys=OFF")
            winner.execute(
                "INSERT INTO subscription_profile_snapshots(token, nodes_json) "
                "VALUES ('missing-client', '[]')"
            )
        winner.commit()
    winner_bytes = winner_path.read_bytes()
    winner_hash = hashlib.sha256(winner_bytes).hexdigest()

    target_path = _retarget(monkeypatch, tmp_path / "target")
    real_link = db_connection.os.link

    def publish_winner(_candidate, destination, **kwargs):
        Path(destination).write_bytes(winner_bytes)
        raise FileExistsError

    monkeypatch.setattr(db_connection.os, "link", publish_winner)
    state = initialize_database()
    monkeypatch.setattr(db_connection.os, "link", real_link)

    assert state["ok"] is (not foreign_key_violation)
    assert hashlib.sha256(target_path.read_bytes()).hexdigest() == winner_hash
    with sqlite3.connect(target_path) as winner:
        assert winner.execute(
            "SELECT value_json FROM settings WHERE key='race-winner'"
        ).fetchone() == ('{"v":7}',)


@pytest.mark.no_database_autoinit
def test_initialization_rejects_corrupt_existing_file_without_replacing_it(monkeypatch, tmp_path: Path) -> None:
    path = _retarget(monkeypatch, tmp_path / "state")
    path.parent.mkdir(parents=True)
    contents = b"not a SQLite database"
    path.write_bytes(contents)

    state = initialize_database()

    assert state["ok"] is False
    assert path.read_bytes() == contents


@pytest.mark.no_database_autoinit
def test_observation_and_writer_open_do_not_create_missing_database(monkeypatch, tmp_path: Path) -> None:
    path = _retarget(monkeypatch, tmp_path / "missing-state")

    with pytest.raises(sqlite3.OperationalError, match="FWROUTER_DATABASE_MISSING"):
        inspect_existing_database_schema()
    with pytest.raises(sqlite3.OperationalError, match="FWROUTER_DATABASE_MISSING"):
        connect()

    assert not path.exists()


@pytest.mark.no_database_autoinit
def test_actual_schema11_shape_is_rejected_intact(monkeypatch, tmp_path: Path) -> None:
    path = _retarget(monkeypatch, tmp_path / "state")
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO schema_meta VALUES ('schema_version', '11');
            CREATE TABLE modules (module_name TEXT PRIMARY KEY, desired_state TEXT NOT NULL);
            INSERT INTO modules VALUES ('legacy-provider', 'enabled');
        """)
    before = hashlib.sha256(path.read_bytes()).hexdigest()

    state = initialize_database()

    assert state["ok"] is False
    assert state["actual_schema_version"] == "11"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    with sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True) as connection:
        assert connection.execute("SELECT * FROM modules").fetchone() == ("legacy-provider", "enabled")


@pytest.mark.no_database_autoinit
def test_health_reports_missing_database_without_creating_it(monkeypatch, tmp_path: Path) -> None:
    _retarget(monkeypatch, tmp_path / "missing-state")
    path = get_settings().paths.db_path
    path.unlink(missing_ok=True)
    Path(f"{path}-wal").unlink(missing_ok=True)
    Path(f"{path}-shm").unlink(missing_ok=True)
    from fwrouter_api.routes.system import health

    response = health()

    assert response.ok is False
    assert response.error is not None
    assert response.error["code"] == "DATABASE_UNAVAILABLE"
    assert not path.exists()


@pytest.mark.no_database_autoinit
@pytest.mark.parametrize("schema_version", ["8", "10", "11", "23", "24", "25", "26"])
def test_unsupported_version_is_rejected_intact(monkeypatch, tmp_path: Path, schema_version: str) -> None:
    path = _retarget(monkeypatch, tmp_path / "state")
    assert initialize_database()["ok"] is True
    db_connection._clear_schema_admission_cache()
    with connect():
        pass
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE schema_meta SET value=? WHERE key='schema_version'", (schema_version,))
        connection.commit()
    before = hashlib.sha256(path.read_bytes()).hexdigest()

    state = initialize_database()

    assert state["ok"] is False
    assert state["actual_schema_version"] == schema_version
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    with pytest.raises(sqlite3.DatabaseError, match="FWROUTER_DATABASE_SCHEMA_UNSUPPORTED"):
        connect()


@pytest.mark.no_database_autoinit
def test_schema26_is_rejected_intact_without_rewriting_identity_records(monkeypatch, tmp_path: Path) -> None:
    path = _retarget(monkeypatch, tmp_path / "state")
    assert initialize_database()["ok"] is True
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO subscription_node_identities(identity_id, origin_server_id, current_server_id, revision, provenance_sha256) "
            "VALUES ('identity-fixture', 'server-origin', 'server-current', 3, ?)",
            ("a" * 64,),
        )
        connection.execute("UPDATE schema_meta SET value='26' WHERE key='schema_version'")
        connection.commit()
    before = hashlib.sha256(path.read_bytes()).hexdigest()

    state = initialize_database()

    assert state["ok"] is False
    assert state["actual_schema_version"] == "26"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    with sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True) as connection:
        assert connection.execute(
            "SELECT origin_server_id, current_server_id, revision FROM subscription_node_identities "
            "WHERE identity_id='identity-fixture'"
        ).fetchone() == ("server-origin", "server-current", 3)


@pytest.mark.no_database_autoinit
def test_schema27_identity_rows_survive_repeated_initialization(monkeypatch, tmp_path: Path) -> None:
    path = _retarget(monkeypatch, tmp_path / "state")
    assert initialize_database()["ok"] is True
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO subscription_node_identities(identity_id, origin_server_id, current_server_id, revision, provenance_sha256) "
            "VALUES ('identity-fixture', 'server-origin', 'server-current', 3, ?)",
            ("a" * 64,),
        )
        connection.execute(
            "INSERT INTO subscription_node_aliases(server_id, identity_id) VALUES ('server-alias', 'identity-fixture')"
        )
        connection.execute(
            "INSERT INTO subscription_node_credentials(scope, identity_id, client_uuid, client_email, epoch) "
            "VALUES ('account', 'identity-fixture', 'uuid-fixture', 'fixture@example.test', 4)"
        )
        connection.commit()

    assert initialize_database()["ok"] is True

    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT origin_server_id, current_server_id, revision FROM subscription_node_identities "
            "WHERE identity_id='identity-fixture'"
        ).fetchone() == ("server-origin", "server-current", 3)
        assert connection.execute(
            "SELECT identity_id FROM subscription_node_aliases WHERE server_id='server-alias'"
        ).fetchone() == ("identity-fixture",)
        assert connection.execute(
            "SELECT client_uuid, client_email, epoch FROM subscription_node_credentials "
            "WHERE identity_id='identity-fixture'"
        ).fetchone() == ("uuid-fixture", "fixture@example.test", 4)


@pytest.mark.no_database_autoinit
def test_database_upgrade_cli_verifies_current_schema_without_mutation(monkeypatch, tmp_path: Path, capsys) -> None:
    from fwrouter_api.cli import main

    path = _retarget(monkeypatch, tmp_path / "state")
    assert initialize_database()["ok"] is True
    before = hashlib.sha256(path.read_bytes()).hexdigest()

    assert main(["database", "upgrade", "--expected-schema", "27"]) == 0

    assert '"status": "already_current"' in capsys.readouterr().out
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


@pytest.mark.no_database_autoinit


@pytest.mark.no_database_autoinit


def test_database_upgrade_cli_rejects_retired_historical_transitions(capsys) -> None:
    from fwrouter_api.cli import main

    assert main(["database", "upgrade", "--expected-schema", "26", "--apply", "--confirm-offline"]) == 2

    output = capsys.readouterr().out
    assert "DATABASE_SCHEMA_MIGRATION_RETIRED" in output
    assert "supported_schema" in output


@pytest.mark.no_database_autoinit
def test_database_upgrade_current_schema_rejects_ancestor_symlink(monkeypatch, tmp_path: Path, capsys) -> None:
    from fwrouter_api.cli import main

    real_root = tmp_path / "real-state"
    _retarget(monkeypatch, real_root)
    assert initialize_database()["ok"] is True
    link_root = tmp_path / "linked-state"
    link_root.symlink_to(real_root, target_is_directory=True)
    monkeypatch.setenv("FWROUTER_STATE_DIR", str(link_root))
    get_settings.cache_clear()

    assert main(["database", "upgrade", "--expected-schema", "27"]) == 1

    assert "DATABASE_PATH_SYMLINK_REJECTED" in capsys.readouterr().out


def test_database_upgrade_cli_rejects_unexpected_arguments() -> None:
    from fwrouter_api.cli import main

    with pytest.raises(SystemExit) as exc:
        main(["database", "upgrade", "--expected-schema", "27", "--unexpected"])

    assert exc.value.code == 2


@pytest.mark.no_database_autoinit
def test_schema_signature_positive_cache_avoids_repeated_metadata_validation(
    monkeypatch, tmp_path: Path,
) -> None:
    _retarget(monkeypatch, tmp_path / "state")
    assert initialize_database()["ok"] is True
    db_connection._clear_schema_admission_cache()
    calls = 0
    original = db_connection.inspect_database_schema

    def counted(connection):
        nonlocal calls
        calls += 1
        return original(connection)

    monkeypatch.setattr(db_connection, "inspect_database_schema", counted)
    with connect():
        pass
    with connect():
        pass

    assert calls == 1
    assert all(db_connection._SCHEMA_ADMISSION_CACHE.values())
    assert len(db_connection._SCHEMA_ADMISSION_CACHE) <= db_connection._SCHEMA_ADMISSION_CACHE_MAX


@pytest.mark.no_database_autoinit
def test_schema_content_replacement_with_same_version_and_cookie_fails_closed(
    monkeypatch, tmp_path: Path,
) -> None:
    path = _retarget(monkeypatch, tmp_path / "state")
    assert initialize_database()["ok"] is True
    db_connection._clear_schema_admission_cache()
    with connect():
        pass
    with sqlite3.connect(path) as connection:
        schema_cookie = connection.execute("PRAGMA schema_version").fetchone()[0]
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("PRAGMA journal_mode=DELETE")
    replacement = path.with_name("replacement.db")
    replacement.write_bytes(path.read_bytes())
    with sqlite3.connect(replacement) as connection:
        connection.execute("PRAGMA writable_schema=ON")
        sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='subject_server_overrides'"
        ).fetchone()[0]
        connection.execute(
            "UPDATE sqlite_master SET sql=? WHERE type='table' AND name='subject_server_overrides'",
            (sql.replace("'server'", "'SERVER'"),),
        )
        connection.execute(f"PRAGMA schema_version={int(schema_cookie)}")
        connection.commit()
    os.replace(replacement, path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA schema_version").fetchone()[0] == schema_cookie
        assert connection.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()[0] == EXPECTED_SCHEMA_VERSION

    with pytest.raises(sqlite3.DatabaseError, match="FWROUTER_DATABASE_SCHEMA_UNSUPPORTED"):
        connect()

    assert len(db_connection._SCHEMA_ADMISSION_CACHE) == 1


@pytest.mark.no_database_autoinit
def test_schema_admission_cache_is_bounded_and_thread_safe(monkeypatch, tmp_path: Path) -> None:
    _retarget(monkeypatch, tmp_path / "state")
    assert initialize_database()["ok"] is True
    db_connection._clear_schema_admission_cache()

    def open_and_close(_index: int) -> bool:
        with connect() as connection:
            return connection.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0] == "27"

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(open_and_close, range(18)))
    assert all(results)
    for index in range(db_connection._SCHEMA_ADMISSION_CACHE_MAX + 8):
        db_connection._remember_schema_admission(("canonical", "27", f"schema-{index}"))
    assert len(db_connection._SCHEMA_ADMISSION_CACHE) == db_connection._SCHEMA_ADMISSION_CACHE_MAX
    assert ("canonical", "27", "schema-0") not in db_connection._SCHEMA_ADMISSION_CACHE
    db_connection._clear_schema_admission_cache()


@pytest.mark.no_database_autoinit
@pytest.mark.parametrize("damage", ["table", "index", "trigger", "check"])
def test_partial_schema27_fails_closed(monkeypatch, tmp_path: Path, damage: str) -> None:
    path = _retarget(monkeypatch, tmp_path / "state")
    assert initialize_database()["ok"] is True
    with sqlite3.connect(path) as connection:
        if damage == "table":
            connection.execute("DROP TABLE traffic_counter_snapshots")
        elif damage == "index":
            connection.execute("DROP INDEX idx_servers_inventory_state")
        elif damage == "trigger":
            connection.execute("CREATE TRIGGER unexpected_trigger AFTER INSERT ON settings BEGIN SELECT 1; END")
        else:
            connection.execute("ALTER TABLE modules RENAME TO modules_saved")
            connection.execute("CREATE TABLE modules(module_name TEXT PRIMARY KEY, desired_state TEXT NOT NULL)")
            connection.execute("INSERT INTO modules(module_name, desired_state) SELECT module_name, desired_state FROM modules_saved")
            connection.execute("DROP TABLE modules_saved")
        connection.commit()

    state = inspect_existing_database_schema()

    assert state["ok"] is False
    with pytest.raises(sqlite3.DatabaseError, match="FWROUTER_DATABASE_SCHEMA_UNSUPPORTED"):
        connect()


@pytest.mark.no_database_autoinit
@pytest.mark.parametrize(
    ("table_name", "old", "new"),
    [
        ("subject_server_overrides", "'server'", "'SERVER'"),
        ("subscription_accounts", "AUTOINCREMENT", ""),
    ],
)
def test_schema_admission_preserves_string_and_autoincrement_semantics(
    monkeypatch, tmp_path: Path, table_name: str, old: str, new: str,
) -> None:
    path = _retarget(monkeypatch, tmp_path / "state")
    assert initialize_database()["ok"] is True
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA writable_schema=ON")
        sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
        ).fetchone()[0]
        assert old in sql
        connection.execute("UPDATE sqlite_master SET sql=? WHERE type='table' AND name=?",
                           (sql.replace(old, new), table_name))
        connection.execute("PRAGMA schema_version=999")
        connection.commit()

    assert inspect_existing_database_schema()["ok"] is False


@pytest.mark.no_database_autoinit
def test_additive_non_unique_index_remains_supported(monkeypatch, tmp_path: Path) -> None:
    path = _retarget(monkeypatch, tmp_path / "state")
    assert initialize_database()["ok"] is True
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE INDEX operator_read_index ON settings(value_json)")
        connection.commit()

    state = inspect_existing_database_schema()
    assert state["ok"] is True, state["problems"]


@pytest.mark.no_database_autoinit
def test_additive_unique_index_is_rejected(monkeypatch, tmp_path: Path) -> None:
    path = _retarget(monkeypatch, tmp_path / "state")
    assert initialize_database()["ok"] is True
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE UNIQUE INDEX operator_unique_index ON settings(key)")
        connection.commit()

    assert inspect_existing_database_schema()["ok"] is False


@pytest.mark.no_database_autoinit
def test_supported_schema27_alter_added_column_layout_is_admitted(monkeypatch, tmp_path: Path) -> None:
    path = _retarget(monkeypatch, tmp_path / "state")
    assert initialize_database()["ok"] is True
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE subject_server_overrides RENAME TO subject_server_overrides_saved")
        connection.execute("""CREATE TABLE subject_server_overrides (
            subject_id TEXT PRIMARY KEY,
            selected_server_id TEXT,
            selected_until TEXT,
            apply_state TEXT NOT NULL DEFAULT 'clean',
            error_code TEXT,
            error_message TEXT,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CHECK (apply_state IN ('clean', 'pending', 'applying', 'failed')),
            FOREIGN KEY (subject_id) REFERENCES subjects(subject_id) ON DELETE CASCADE,
            FOREIGN KEY (selected_server_id) REFERENCES servers(server_id) ON DELETE SET NULL
        )""")
        connection.execute("""INSERT INTO subject_server_overrides(
            subject_id, selected_server_id, selected_until, apply_state, error_code, error_message, updated_at)
            SELECT subject_id, selected_server_id, selected_until, apply_state, error_code, error_message, updated_at
            FROM subject_server_overrides_saved""")
        connection.execute("DROP TABLE subject_server_overrides_saved")
        connection.execute("""ALTER TABLE subject_server_overrides ADD COLUMN selected_target_kind TEXT NOT NULL DEFAULT 'server'
            CHECK (selected_target_kind IN ('server', 'vpn_auto')
                   AND (selected_target_kind = 'server' OR selected_server_id IS NULL))""")
        connection.execute("CREATE INDEX idx_subject_server_overrides_until ON subject_server_overrides(selected_until)")
        connection.commit()

    state = inspect_existing_database_schema()
    from fwrouter_api.db.schema_state import _canonical_schema_contract, _table_semantics
    expected = _canonical_schema_contract()[1]["subject_server_overrides"]
    with sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        actual = _table_semantics(connection, "subject_server_overrides")
    assert state["ok"] is True, (state["problems"], actual, expected)
