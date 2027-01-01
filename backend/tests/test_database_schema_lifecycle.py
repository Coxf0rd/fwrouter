from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import pytest

from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import (
    connect, get_schema_path, initialize_database, inspect_existing_database_schema,
)
from fwrouter_api.db import connection as db_connection
from fwrouter_api.db.schema_state import EXPECTED_SCHEMA_VERSION


def _retarget(monkeypatch: pytest.MonkeyPatch, root: Path) -> Path:
    monkeypatch.setenv("FWROUTER_STATE_DIR", str(root))
    get_settings.cache_clear()
    return get_settings().paths.db_path




def _install_known_legacy_schema27_profile(
    path: Path, *, origin: int | str, tables_override: tuple[str, ...] | None = None,
) -> None:
    """Build the reviewed baseline 7/10/11→27 DDL profile without migrations."""
    with sqlite3.connect(path) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=OFF")
        tables = list(tables_override or ("routing_global_state", "server_preferences"))
        if tables_override is None and origin == 7:
            tables.extend(("modules", "server_custom_https_proxy"))
        for table in tables:
            sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,),
            ).fetchone()[0]
            if table == "routing_global_state":
                for column in (
                    "desired_fixed_server_id", "applied_fixed_server_id", "active_auto_server_id",
                ):
                    sql = re.sub(
                        rf",\s*FOREIGN KEY\s*\(\s*{column}\s*\)"
                        r"\s*REFERENCES\s*servers\s*\(\s*server_id\s*\)"
                        r"\s*ON DELETE SET NULL",
                        "", sql, flags=re.IGNORECASE,
                    )
            if table == "server_preferences":
                sql = re.sub(
                    r",\s*CHECK\s*\(\s*vpn_auto_priority_origin\s+IN\s*"
                    r"\(\s*'auto'\s*,\s*'manual'\s*,\s*'legacy'\s*\)\s*\)",
                    "", sql, flags=re.IGNORECASE,
                )
                sql = re.sub(
                    r"(vpn_auto_priority_origin\s+TEXT\s+NOT NULL\s+DEFAULT\s+'legacy')",
                    r"\1 CHECK (vpn_auto_priority_origin IN ('auto', 'manual', 'legacy'))",
                    sql, flags=re.IGNORECASE,
                )
                if origin == 7:
                    sql = re.sub(
                        r",\s*CHECK\s*\(\s*vpn_auto_priority\s*>=\s*-1\s*"
                        r"AND\s*vpn_auto_priority\s*<=\s*5\s*\)",
                        "", sql, flags=re.IGNORECASE,
                    )
                    sql = re.sub(
                        r"(vpn_auto_priority\s+INTEGER\s+NOT NULL\s+DEFAULT\s+0)",
                        r"\1 CHECK (vpn_auto_priority >= -1 AND vpn_auto_priority <= 5)",
                        sql, flags=re.IGNORECASE,
                    )
            if origin == 7 and table == "modules":
                sql = re.sub(
                    r",\s*CHECK\s*\(\s*lifecycle_mode\s+IN\s*"
                    r"\(\s*'none'\s*,\s*'managed'\s*,\s*'external'\s*\)\s*\)",
                    "", sql, flags=re.IGNORECASE,
                )
                sql = re.sub(
                    r"(lifecycle_mode\s+TEXT\s+NOT NULL\s+DEFAULT\s+'none')",
                    r"\1 CHECK (lifecycle_mode IN ('none', 'managed', 'external'))",
                    sql, flags=re.IGNORECASE,
                )
            if origin == 7 and table == "server_custom_https_proxy":
                sql = re.sub(
                    r",\s*CHECK\s*\(\s*proxy_type\s+IN\s*"
                    r"\(\s*'http'\s*,\s*'socks5'\s*\)\s*\)",
                    "", sql, flags=re.IGNORECASE,
                )
                sql = re.sub(
                    r"(proxy_type\s+TEXT\s+NOT NULL\s+DEFAULT\s+'http')",
                    r"\1 CHECK (proxy_type IN ('http', 'socks5'))",
                    sql, flags=re.IGNORECASE,
                )
            if origin == "deployment" and table == "server_ping_state":
                sql = re.sub(
                    r",\s*CHECK\s*\(\s*manual_status\s+IS\s+NULL\s+OR\s+"
                    r"manual_status\s+IN\s*\(\s*'unknown'\s*,\s*'success'\s*,\s*"
                    r"'failed'\s*,\s*'skipped'\s*\)\s*\)",
                    "", sql, flags=re.IGNORECASE,
                )
                assert "CHECK (manual_status" not in sql
            legacy_name = f"{table}_legacy_profile"
            sql = re.sub(rf"^CREATE TABLE\s+{table}\b", f"CREATE TABLE {legacy_name}",
                         sql, flags=re.IGNORECASE)
            columns = [str(row["name"]) for row in connection.execute(f'PRAGMA table_info("{table}")')]
            quoted_columns = ", ".join('"' + name.replace('"', '""') + '"' for name in columns)
            connection.execute(sql)
            connection.execute(
                f'INSERT INTO "{legacy_name}" ({quoted_columns}) '
                f'SELECT {quoted_columns} FROM "{table}"'
            )
            connection.execute(f'DROP TABLE "{table}"')
            connection.execute(f'ALTER TABLE "{legacy_name}" RENAME TO "{table}"')
        connection.commit()
        connection.executescript(get_schema_path().read_text(encoding="utf-8"))


def _install_deployment_legacy_schema27_profile(path: Path) -> None:
    """Compose the observed 7→8 and 13→15 ALTER-addition DDL on a canonical fixture."""
    _install_known_legacy_schema27_profile(
        path, origin=10, tables_override=("server_preferences",),
    )
    _install_known_legacy_schema27_profile(
        path, origin=7, tables_override=("modules", "server_custom_https_proxy"),
    )
    _install_known_legacy_schema27_profile(
        path, origin="deployment", tables_override=("server_ping_state",),
    )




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


@pytest.mark.no_database_autoinit
@pytest.mark.parametrize(
    ("origin", "profile"),
    [
        (7, "legacy_migrated_schema27_from_7"),
        (10, "legacy_migrated_schema27_from_10_or_11"),
        ("deployment", "legacy_migrated_schema27_manual_ping_additive"),
    ],
)
def test_legacy_schema27_profiles_are_explicit_preflight_only(
    monkeypatch, tmp_path: Path, origin: int | str, profile: str, capsys,
) -> None:
    path = _retarget(monkeypatch, tmp_path / "state")
    assert initialize_database()["ok"]
    if origin == "deployment":
        _install_deployment_legacy_schema27_profile(path)
    else:
        _install_known_legacy_schema27_profile(path, origin=origin)

    before = hashlib.sha256(path.read_bytes()).hexdigest()
    assert inspect_existing_database_schema()["ok"] is False
    assert initialize_database()["ok"] is False
    with pytest.raises(sqlite3.DatabaseError, match="FWROUTER_DATABASE_SCHEMA_UNSUPPORTED"):
        with connect():
            pytest.fail("historical profile must not admit a runtime writer")

    from fwrouter_api.cli import main
    assert main(["database", "upgrade", "--expected-schema", "27"]) == 1
    assert "DATABASE_SCHEMA_PREFLIGHT_FAILED" in capsys.readouterr().out
    assert main(["database", "preflight", "--expected-schema", "27"]) == 1
    assert "DATABASE_SCHEMA_PREFLIGHT_FAILED" in capsys.readouterr().out
    assert main(["database", "preflight", "--expected-schema", "27",
                 "--compatibility-profile", profile]) == 0
    assert json.loads(capsys.readouterr().out)["compatibility_profile"] == profile
    other = "legacy_migrated_schema27_manual_ping_additive"
    if profile == other:
        other = "legacy_migrated_schema27_from_7"
    assert main(["database", "preflight", "--expected-schema", "27",
                 "--compatibility-profile", other]) == 1
    assert "DATABASE_SCHEMA_COMPATIBILITY_PROFILE_MISMATCH" in capsys.readouterr().out
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


@pytest.mark.no_database_autoinit
@pytest.mark.parametrize("mutation", ["unique_index", "trigger", "unreviewed_check"])
def test_legacy_schema27_preflight_rejects_near_misses(monkeypatch, tmp_path: Path, mutation: str, capsys) -> None:
    path = _retarget(monkeypatch, tmp_path / "state")
    assert initialize_database()["ok"]
    _install_deployment_legacy_schema27_profile(path)
    with sqlite3.connect(path) as connection:
        if mutation == "unique_index":
            connection.execute("CREATE UNIQUE INDEX extra_legacy_unique ON server_preferences(updated_at)")
        elif mutation == "trigger":
            connection.execute("CREATE TRIGGER extra_legacy_trigger AFTER INSERT ON server_ping_state BEGIN SELECT 1; END")
        else:
            connection.execute("PRAGMA foreign_keys=OFF")
            sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='server_ping_state'"
            ).fetchone()[0]
            connection.execute("DROP TABLE server_ping_state")
            connection.execute(sql.replace("manual_status TEXT", "manual_status TEXT CHECK (manual_status IN ('unknown'))"))
        connection.commit()

    from fwrouter_api.cli import main
    assert main(["database", "preflight", "--expected-schema", "27"]) == 1
    assert "DATABASE_SCHEMA_PREFLIGHT_FAILED" in capsys.readouterr().out


def _offline_schema27_copy(root: Path, origin: int | str) -> Path:
    root.mkdir(mode=0o700)
    path = root / "fwrouter.db"
    path.touch(mode=0o600)
    with sqlite3.connect(path) as connection:
        connection.executescript(get_schema_path().read_text(encoding="utf-8"))
        connection.executescript("""
            PRAGMA application_id = 1037;
            PRAGMA user_version = 27;
            INSERT INTO settings (rowid, key, value_json) VALUES (103, 'fixture.binary', X'004142');
            INSERT INTO servers (rowid, server_id, server_name)
            VALUES (17, 'fixture-server', 'Fixture Server');
            INSERT INTO routing_global_state (id, desired_fixed_server_id, applied_fixed_server_id, active_auto_server_id)
            VALUES (1, 'fixture-server', 'fixture-server', 'fixture-server');
            INSERT INTO server_preferences (server_id, vpn_auto_priority, vpn_auto_priority_origin)
            VALUES ('fixture-server', -1, 'manual');
            INSERT INTO server_custom_https_proxy (server_id, host, port, username, password)
            VALUES ('fixture-server', 'proxy.invalid', 8443, 'fixture-user', 'fixture-value');
            INSERT INTO server_ping_state (server_id, status, manual_status, manual_ping_ms, manual_metadata_json)
            VALUES ('fixture-server', 'success', 'success', 12, '{"fixture":true}');
            INSERT INTO subscription_accounts (account_id, slug) VALUES (11, 'fixture'), (401, 'retired');
            INSERT INTO subscription_clients (client_id, account_id, token)
            VALUES (13, 11, 'fixture-token'), (601, 401, 'retired-token');
            DELETE FROM subscription_accounts WHERE account_id = 401;
        """)
        connection.execute("UPDATE modules SET status_text = ? WHERE module_name = 'core'",
                           ("fixture\x00status",))
    if origin == "deployment":
        _install_deployment_legacy_schema27_profile(path)
    else:
        _install_known_legacy_schema27_profile(path, origin=origin)
    with sqlite3.connect(path) as connection:
        # The profile fixture rebuilds these tables; set non-default rowids
        # and a missing seed row afterward to exercise data preservation.
        connection.execute("DELETE FROM modules WHERE module_name = 'selector'")
        connection.execute("UPDATE modules SET rowid = 97 WHERE module_name = 'core'")
        connection.execute("UPDATE server_preferences SET rowid = 113 WHERE server_id = 'fixture-server'")
        connection.execute("CREATE INDEX fixture_legacy_index ON server_preferences (remembered_until DESC)")
    return path


def _offline_normalization_args(source: Path, output: Path, *flags: str) -> list[str]:
    return [
        "database", "normalize-schema27", "--source", str(source), "--output", str(output),
        "--confirm-offline", *flags,
    ]


@pytest.mark.no_database_autoinit
@pytest.mark.parametrize(("origin", "profile"), [
    (7, "legacy_migrated_schema27_from_7"),
    (10, "legacy_migrated_schema27_from_10_or_11"),
    ("deployment", "legacy_migrated_schema27_manual_ping_additive"),
])
def test_normalize_schema27_copy_verifies_data_and_byte_exact_rollback(
    monkeypatch, tmp_path: Path, capsys, origin: int | str, profile: str,
) -> None:
    from contextlib import closing

    from fwrouter_api.cli import main
    from fwrouter_api.db.schema_state import inspect_database_schema

    source = _offline_schema27_copy(tmp_path / "offline", origin)
    output_dir = tmp_path / "normalized"
    output_dir.mkdir(mode=0o700)
    output = output_dir / "fwrouter.db"
    original_bytes = source.read_bytes()
    exit_code = main(_offline_normalization_args(source, output, "--compatibility-profile", profile))
    receipt = json.loads(capsys.readouterr().out)
    assert exit_code == 0, receipt
    assert receipt == {
        "ok": True, "status": "normalized", "compatibility_profile": profile, "target_schema": 27,
        "data_preserved": True, "foreign_key_violations": 0, "integrity": "ok", "source_unchanged": True,
        "source_sha256": hashlib.sha256(original_bytes).hexdigest(),
        "output_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
    }
    assert source.read_bytes() == original_bytes
    assert (output.stat().st_mode & 0o777) == 0o600
    assert set(output_dir.iterdir()) == {output}
    assert set(source.parent.iterdir()) == {source}

    # Reconstitute the recovery file from the intact preimage, as an operator
    # would on a separate workspace, and verify it against the receipt.
    rollback = tmp_path / "recovered.sqlite"
    rollback.write_bytes(source.read_bytes())
    assert hashlib.sha256(rollback.read_bytes()).hexdigest() == receipt["source_sha256"]
    with closing(sqlite3.connect(rollback)) as prior, closing(sqlite3.connect(output)) as after:
        prior.row_factory = after.row_factory = sqlite3.Row
        before_schema = inspect_database_schema(prior, allow_legacy_schema27_profiles=True)
        assert before_schema["compatibility_profile"] == profile
        assert not inspect_database_schema(prior)["ok"]
        assert inspect_database_schema(after)["ok"]
        for db in (prior, after):
            assert [tuple(row) for row in db.execute("PRAGMA integrity_check")] == [("ok",)]
            assert list(db.execute("PRAGMA foreign_key_check")) == []
            assert db.execute("PRAGMA application_id").fetchone()[0] == 1037
            assert db.execute("PRAGMA user_version").fetchone()[0] == 27
        for query, expected in {
            "SELECT name, seq FROM sqlite_sequence ORDER BY name": [
                ("subscription_accounts", 401), ("subscription_clients", 601),
            ],
            "SELECT rowid, status_text FROM modules WHERE module_name = 'core'": [(97, "fixture\x00status")],
            "SELECT module_name FROM modules WHERE module_name = 'selector'": [],
            "SELECT rowid, value_json FROM settings WHERE key = 'fixture.binary'": [(103, b"\x00AB")],
            "SELECT rowid, vpn_auto_priority, vpn_auto_priority_origin FROM server_preferences": [(113, -1, "manual")],
            "SELECT host, port, username, password FROM server_custom_https_proxy": [
                ("proxy.invalid", 8443, "fixture-user", "fixture-value"),
            ],
            "SELECT manual_status, manual_ping_ms, manual_metadata_json FROM server_ping_state": [
                ("success", 12, '{"fixture":true}'),
            ],
            "SELECT client_id, account_id, token FROM subscription_clients": [(13, 11, "fixture-token")],
            "SELECT desired_fixed_server_id, applied_fixed_server_id, active_auto_server_id FROM routing_global_state": [
                ("fixture-server", "fixture-server", "fixture-server"),
            ],
        }.items():
            assert [tuple(row) for row in prior.execute(query)] == expected
            assert [tuple(row) for row in after.execute(query)] == expected
        assert after.execute("SELECT 1 FROM sqlite_master WHERE name='fixture_legacy_index'").fetchone()
        assert len(after.execute("PRAGMA foreign_key_list(routing_global_state)").fetchall()) == 3

    assert _retarget(monkeypatch, output_dir) == output
    assert main(["database", "upgrade", "--expected-schema", "27"]) == 0
    assert json.loads(capsys.readouterr().out)["database_changed"] is False


@pytest.mark.no_database_autoinit
@pytest.mark.parametrize(("origin", "damage", "code"), [
    (7, "new_foreign_key", "DATABASE_NORMALIZATION_FOREIGN_KEY_FAILED"),
    (7, "existing_foreign_key", "DATABASE_NORMALIZATION_FOREIGN_KEY_FAILED"),
    ("deployment", "new_check", "DATABASE_NORMALIZATION_CANONICAL_CONSTRAINT_FAILED"),
    ("deployment", "existing_check", "DATABASE_NORMALIZATION_INTEGRITY_FAILED"),
    ("deployment", "inexact_profile", "DATABASE_NORMALIZATION_HISTORICAL_PROFILE_REQUIRED"),
    ("deployment", "profile_mismatch", "DATABASE_SCHEMA_COMPATIBILITY_PROFILE_MISMATCH"),
])
def test_normalize_schema27_does_not_publish_when_validation_fails(
    tmp_path: Path, capsys, origin: int | str, damage: str, code: str,
) -> None:
    from fwrouter_api.cli import main

    source = _offline_schema27_copy(tmp_path / "offline", origin)
    flags = []
    with sqlite3.connect(source) as connection:
        if damage == "new_foreign_key":
            connection.execute("UPDATE routing_global_state SET desired_fixed_server_id = 'unresolved-fixture'")
        elif damage == "existing_foreign_key":
            connection.execute("DELETE FROM servers WHERE server_id = 'fixture-server'")
        elif damage == "new_check":
            connection.execute("UPDATE server_ping_state SET manual_status = 'unreviewed'")
        elif damage == "existing_check":
            connection.execute("PRAGMA ignore_check_constraints=ON")
            connection.execute("UPDATE server_ping_state SET status = 'unreviewed'")
        elif damage == "inexact_profile":
            connection.execute("CREATE UNIQUE INDEX fixture_legacy_unique ON server_preferences(updated_at)")
        elif damage == "profile_mismatch":
            flags = ["--compatibility-profile", "legacy_migrated_schema27_from_7"]

    output = source.with_name("normalized.sqlite")
    before = source.read_bytes()
    assert main(_offline_normalization_args(source, output, *flags)) == 1
    assert json.loads(capsys.readouterr().out) == {"ok": False, "error_code": code}
    assert source.read_bytes() == before
    assert set(source.parent.iterdir()) == {source}


@pytest.mark.no_database_autoinit
@pytest.mark.parametrize(("unsafe", "code"), [
    ("sidecar", "DATABASE_NORMALIZATION_SIDECARS_PRESENT"),
    ("wal", "DATABASE_NORMALIZATION_STANDALONE_COPY_REQUIRED"),
    ("parent_alias", "DATABASE_NORMALIZATION_UNSAFE_DIRECTORY"),
    ("source_link", "DATABASE_NORMALIZATION_UNSAFE_SOURCE"),
    ("source_hardlink", "DATABASE_NORMALIZATION_UNSAFE_SOURCE"),
    ("existing_output", "DATABASE_NORMALIZATION_OUTPUT_EXISTS"),
    ("same_file", "DATABASE_NORMALIZATION_OUTPUT_EXISTS"),
    ("runtime_state", "DATABASE_NORMALIZATION_OFFLINE_PATH_REQUIRED"),
])
def test_normalize_schema27_rejects_unsafe_paths_without_rewriting(
    monkeypatch, tmp_path: Path, capsys, unsafe: str, code: str,
) -> None:
    from contextlib import closing

    from fwrouter_api.cli import main

    source = _offline_schema27_copy(tmp_path / "offline", 7)
    output = source.with_name("normalized.sqlite")
    argument = source
    if unsafe == "sidecar":
        source.with_name(source.name + "-journal").touch()
    elif unsafe == "wal":
        with closing(sqlite3.connect(source)) as connection:
            assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    elif unsafe == "parent_alias":
        argument = source.parent / "missing" / ".." / source.name
    elif unsafe == "source_link":
        argument = source.with_name("symlink.sqlite")
        argument.symlink_to(source)
    elif unsafe == "source_hardlink":
        argument = source.with_name("hardlink.sqlite")
        os.link(source, argument)
    elif unsafe == "existing_output":
        output.write_bytes(b"existing output")
    elif unsafe == "same_file":
        output = source
    elif unsafe == "runtime_state":
        _retarget(monkeypatch, source.parent)
    initial_entries = set(source.parent.iterdir())
    before = source.read_bytes()
    assert main(_offline_normalization_args(argument, output)) == 1
    assert json.loads(capsys.readouterr().out) == {"ok": False, "error_code": code}
    assert source.read_bytes() == before
    assert set(source.parent.iterdir()) == initial_entries
    if unsafe == "existing_output":
        assert output.read_bytes() == b"existing output"


@pytest.mark.no_database_autoinit
def test_normalize_schema27_revalidates_rollback_preimage_before_publishing(
    monkeypatch, tmp_path: Path, capsys,
) -> None:
    from fwrouter_api.cli import main
    from fwrouter_api.db import schema27_normalization as normalization

    source = _offline_schema27_copy(tmp_path / "offline", 7)
    output = source.with_name("normalized.sqlite")
    normalize = normalization._normalize_candidate

    def change_source_stamp(candidate: Path, expected_profile: str | None) -> str:
        result = normalize(candidate, expected_profile)
        info = source.stat()
        os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))
        return result

    monkeypatch.setattr(normalization, "_normalize_candidate", change_source_stamp)
    before = source.read_bytes()
    assert main(_offline_normalization_args(source, output)) == 1
    assert json.loads(capsys.readouterr().out) == {"ok": False, "error_code": "DATABASE_NORMALIZATION_SOURCE_CHANGED"}
    assert source.read_bytes() == before
    assert set(source.parent.iterdir()) == {source}


@pytest.mark.no_database_autoinit
def test_normalize_schema27_rejects_canonical_candidate_with_changed_data(
    monkeypatch, tmp_path: Path, capsys,
) -> None:
    from fwrouter_api.cli import main
    from fwrouter_api.db import schema27_normalization as normalization

    source = _offline_schema27_copy(tmp_path / "offline", 7)
    output = source.with_name("normalized.sqlite")
    rebuild = normalization._rebuild_table

    def change_sequence(connection: sqlite3.Connection, name: str, ddl: str) -> None:
        rebuild(connection, name, ddl)
        connection.execute("UPDATE sqlite_sequence SET seq = seq + 1 WHERE name = 'subscription_accounts'")

    monkeypatch.setattr(normalization, "_rebuild_table", change_sequence)
    before = source.read_bytes()
    assert main(_offline_normalization_args(source, output)) == 1
    assert json.loads(capsys.readouterr().out) == {"ok": False, "error_code": "DATABASE_NORMALIZATION_DATA_MISMATCH"}
    assert source.read_bytes() == before
    assert set(source.parent.iterdir()) == {source}


@pytest.mark.no_database_autoinit
def test_normalize_schema27_refuses_unconfirmed_operation(
    tmp_path: Path, capsys,
) -> None:
    from fwrouter_api.cli import main

    source = _offline_schema27_copy(tmp_path / "offline", 7)
    output = source.with_name("normalized.sqlite")
    args = _offline_normalization_args(source, output)
    args.remove("--confirm-offline")
    before = source.read_bytes()
    assert main(args) == 2
    assert json.loads(capsys.readouterr().out) == {
        "ok": False, "error_code": "DATABASE_NORMALIZATION_OFFLINE_CONFIRMATION_REQUIRED",
    }
    assert source.read_bytes() == before
    assert set(source.parent.iterdir()) == {source}


@pytest.mark.no_database_autoinit
def test_normalize_schema27_publish_does_not_replace_concurrent_output(
    monkeypatch, tmp_path: Path, capsys,
) -> None:
    from fwrouter_api.cli import main
    from fwrouter_api.db import schema27_normalization as normalization

    source = _offline_schema27_copy(tmp_path / "offline", 7)
    output = source.with_name("normalized.sqlite")
    real_link = os.link

    def concurrent_publish(candidate: Path, destination: Path, **options) -> None:
        assert destination == output
        output.write_bytes(b"concurrent output")
        real_link(candidate, destination, **options)

    monkeypatch.setattr(normalization.os, "link", concurrent_publish)
    before = source.read_bytes()
    assert main(_offline_normalization_args(source, output)) == 1
    assert json.loads(capsys.readouterr().out) == {"ok": False, "error_code": "DATABASE_NORMALIZATION_OUTPUT_EXISTS"}
    assert source.read_bytes() == before
    assert output.read_bytes() == b"concurrent output"
    assert set(source.parent.iterdir()) == {source, output}
