"""Small shared fixtures for backend tests with identical setup contracts."""

from __future__ import annotations

import json
import hashlib
import os
from contextlib import contextmanager
from pathlib import Path
import secrets
from typing import Any


def configure_test_state_dir(monkeypatch: Any, tmp_path: Path) -> None:
    """Point a test at its private state root and clear cached settings."""
    monkeypatch.setenv("FWROUTER_STATE_DIR", str(tmp_path / "state"))
    from fwrouter_api.core.config import get_settings

    get_settings.cache_clear()


def healthy_bootstrap_report() -> dict[str, object]:
    """Return the public startup-result shape for isolated lifespan tests."""
    return {"database_schema": {"ok": True, "status": "ok"}}


@contextmanager
def sqlite_temp_trigger_on_connections(monkeypatch: Any, trigger_sql: str):
    """Install a TEMP-only SQLite fault trigger after normal schema admission.

    The trigger lives on each test connection, so production schema admission
    remains strict and the real SQLite constraint failure is still exercised.
    """
    from fwrouter_api.db import connection as db_connection
    from fwrouter_api.services import jobs_retention

    original_connect = db_connection.connect

    def connect_with_fault():
        connection = original_connect()
        try:
            connection.execute(trigger_sql)
        except Exception:
            connection.close()
            raise
        return connection

    with monkeypatch.context() as patch:
        patch.setattr(db_connection, "connect", connect_with_fault)
        patch.setattr(jobs_retention, "connect", connect_with_fault)
        yield


def configure_test_state_dir_and_clear_live_probe_cache(monkeypatch: Any, tmp_path: Path) -> None:
    """Configure private test state and clear the process-local probe cache."""
    configure_test_state_dir(monkeypatch, tmp_path)
    from fwrouter_api.services.live_probe_cache import clear_live_probe_cache

    clear_live_probe_cache()


def configure_test_state_dir_without_schedulers(monkeypatch: Any, tmp_path: Path) -> None:
    """Use isolated state while disabling the three test-sensitive schedulers."""
    monkeypatch.setenv("FWROUTER_STATE_DIR", str(tmp_path / "state"))
    for name in (
        "FWROUTER_MAINTENANCE_SCHEDULER_ENABLED",
        "FWROUTER_WATCHDOG_SCHEDULER_ENABLED",
        "FWROUTER_RUNTIME_CONVERGENCE_SCHEDULER_ENABLED",
    ):
        monkeypatch.setenv(name, "false")
    from fwrouter_api.core.config import get_settings

    get_settings.cache_clear()


def registry_test_paths(monkeypatch: Any, root: Path) -> tuple[Path, Path, Path, Path]:
    """Keep the registry, selector, lock, fence and pending updates under one test root."""
    from fwrouter_api.services import api_client_registry as registry

    host = root / "etc" / "fwrouter"
    host.mkdir(parents=True, mode=0o700)
    verifier = host / "presentation-client-list-verifier.json"
    monkeypatch.setattr(registry, "REGISTRY_PATH", host / "api-clients.json")
    monkeypatch.setattr(registry, "SELECTOR_PATH", verifier)
    monkeypatch.setattr(registry, "FENCE_PATH", host / "api-clients.required")
    monkeypatch.setattr(registry, "PENDING_PATH", host / "api-clients.pending")
    monkeypatch.setattr(registry, "LOCK_PATH", host / "api-clients.lock")
    monkeypatch.setattr(registry, "_trusted_uid", os.getuid)
    return host, verifier, registry.REGISTRY_PATH, registry.FENCE_PATH


def presentation_test_tokens(monkeypatch: Any, root: Path) -> dict[str, str]:
    from fwrouter_api.services import api_client_registry_admin as admin

    host, *_ = registry_test_paths(monkeypatch, root)
    parser = admin._parser()
    admin._run(parser.parse_args(["init", "--canonical-origin", "https://router.example.test"]))
    tokens = {}
    clients = (("web_ui", "write", "ui.client-list.write"),
               ("cli", "operator", "ui.client-list.write"), ("web_ui", "read", "events.read"))
    for revision, (kind, tag, scope) in enumerate(clients, 1):
        path = host / f"{tag}.token"
        admin._run(parser.parse_args([
            "create", "--kind", kind, "--tag", tag, "--scope", scope,
            "--expected-revision", str(revision), "--secret-file", str(path),
        ]))
        tokens[tag] = path.read_text(encoding="ascii").strip()
    admin._run(parser.parse_args(["cutover", "--expected-revision", str(len(clients) + 1)]))
    return tokens


def maintenance_import_test_client(
    monkeypatch: Any, tmp_path: Path, *, raise_server_exceptions: bool = True,
):
    """Create an isolated TestClient and synthetic, request-scoped import grant."""
    from fastapi.testclient import TestClient

    from fwrouter_api.main import create_app
    from fwrouter_api.services import control_plane_import_admission as admission

    token = secrets.token_hex(32)
    verifier = tmp_path / "etc" / "fwrouter" / "maintenance-import-verifier.json"
    verifier.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    verifier.parent.chmod(0o700)
    verifier.write_text(json.dumps({
        "schema_version": 1,
        "principal": "maintenance-operator",
        "scope": "control-plane.import",
        "token_sha256": hashlib.sha256(token.encode("ascii")).hexdigest(),
    }), encoding="utf-8")
    verifier.chmod(0o600)
    monkeypatch.setattr(admission, "VERIFIER_PATH", verifier)
    monkeypatch.setattr(admission, "_trusted_uid", lambda: os.getuid())
    monkeypatch.setattr(admission, "_effective_uid", lambda: os.getuid())
    return TestClient(
        create_app(enable_startup_tasks=False),
        client=("127.0.0.1", 45678),
        raise_server_exceptions=raise_server_exceptions,
        headers={
            "Host": "127.0.0.1:5000",
            "Authorization": f"Bearer {token}",
        },
    )


def database_table_snapshot() -> dict[str, list[dict[str, object]]]:
    """Capture every application table for read-only endpoint contracts."""
    from fwrouter_api.db.connection import db_session

    with db_session() as connection:
        names = [
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        return {
            table: sorted(
                (dict(row) for row in connection.execute(f'SELECT * FROM "{table}"').fetchall()),
                key=lambda row: json.dumps(row, ensure_ascii=False, sort_keys=True, default=str),
            )
            for table in names
        }


def database_table_diff(
    before: dict[str, list[dict[str, object]]],
    after: dict[str, list[dict[str, object]]],
) -> dict[str, dict[str, list[dict[str, object]]]]:
    """Return exact row additions/removals by table for assertion diagnostics."""
    changed: dict[str, dict[str, list[dict[str, object]]]] = {}
    for table in sorted(before.keys() | after.keys()):
        old_rows, new_rows = before.get(table, []), after.get(table, [])
        if old_rows == new_rows:
            continue
        old_index = {
            json.dumps(row, ensure_ascii=False, sort_keys=True, default=str): row
            for row in old_rows
        }
        new_index = {
            json.dumps(row, ensure_ascii=False, sort_keys=True, default=str): row
            for row in new_rows
        }
        changed[table] = {
            "removed": [old_index[key] for key in sorted(old_index.keys() - new_index.keys())],
            "added": [new_index[key] for key in sorted(new_index.keys() - old_index.keys())],
        }
    return changed


@contextmanager
def offline_maintenance_test_lease(monkeypatch: Any):
    """Real owned file locks; host unit state alone is a synthetic fixture."""
    import fcntl
    import uuid
    from fwrouter_api.core.config import get_settings
    from fwrouter_api.services import maintenance_lifecycle_admission as admission

    root = get_settings().paths.state_dir
    directory = root / "state" / "controlled-rollout"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    for path in (root, root / "state", directory):
        path.chmod(0o700)
    checkpoint = directory / "pending.json"
    checkpoint.write_text(json.dumps({
        "operation_id": str(uuid.uuid4()), "status": "pending",
        "maintenance_operation": {"kind": "database_rebuild", "status": "pending"},
    }))
    checkpoint.chmod(0o600)
    lifecycle_fd = os.open(directory / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    maintenance_fd = os.open(directory / ".maintenance.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lifecycle_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with monkeypatch.context() as patch:
            patch.setattr(admission, "_trusted_uid", os.getuid)
            patch.setattr(admission, "_require_units_stopped", lambda: None)
            with admission.offline_rebuild_lease(maintenance_fd, lifecycle_fd, state_root=root):
                yield
    finally:
        os.close(maintenance_fd)
        os.close(lifecycle_fd)
