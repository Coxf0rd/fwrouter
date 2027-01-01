from __future__ import annotations

import hashlib
import importlib.util
import os
import socket
import sqlite3
import stat
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from _fwrouter_test_isolation_bootstrap import OWNED_ROOT, STATE_ROOT, path_is_protected
import _fwrouter_test_isolation_bootstrap as isolation_bootstrap
from fwrouter_api.core.config import Settings


def test_bootstrap_uses_owned_state_and_disables_deployed_dotenv() -> None:
    assert OWNED_ROOT is not None
    assert STATE_ROOT is not None
    assert Settings.model_config.get("env_file") is None
    current_state = Path(os.environ["FWROUTER_STATE_DIR"])
    assert current_state.is_relative_to(OWNED_ROOT)
    assert Settings().paths.state_dir.resolve() == current_state.resolve()
    assert Settings().paths.run_dir.resolve() == (current_state / "run").resolve()
    assert not path_is_protected(current_state / "fwrouter.db")
    assert not path_is_protected(current_state / "run" / "xray-writer.lock")


def test_bootstrap_allows_private_owned_temp_descriptor_without_fchmod(tmp_path: Path) -> None:
    descriptor, raw_path = tempfile.mkstemp(prefix="private-candidate-", dir=tmp_path)
    candidate = Path(raw_path)
    try:
        info = os.fstat(descriptor)
        assert stat.S_ISREG(info.st_mode)
        assert stat.S_IMODE(info.st_mode) == 0o600
        payload = b"private candidate bytes\n"
        assert os.write(descriptor, payload) == len(payload)
        os.fsync(descriptor)
        assert candidate.read_bytes() == payload
    finally:
        os.close(descriptor)
        candidate.unlink(missing_ok=True)

    outside_path = Path("/tmp") / f"fwrouter-unowned-write-{os.getpid()}"
    with pytest.raises(PermissionError, match="outside owned state"):
        isolation_bootstrap._deny_unsafe_python_capabilities(
            "open", (str(outside_path), "w", os.O_WRONLY | os.O_CREAT),
        )


def test_bootstrap_denies_production_paths_processes_and_network() -> None:
    with pytest.raises(PermissionError, match="outside owned state"):
        with open("/opt/fwrouter-api/.env", encoding="utf-8"):
            pass

    with pytest.raises(PermissionError, match="SQLite outside owned state"):
        sqlite3.connect("/var/lib/fwrouter-v2/fwrouter.db")

    with pytest.raises(PermissionError, match="process execution"):
        subprocess.run(["true"], check=False)

    with pytest.raises(PermissionError, match="socket capability"):
        socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    left, right = socket.socketpair()
    left.close()
    right.close()


def test_bootstrap_allows_sqlite_only_inside_owned_state(tmp_path: Path) -> None:
    assert STATE_ROOT is not None
    db_path = tmp_path / "bootstrap-probe.sqlite"
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("CREATE TABLE probe (value INTEGER NOT NULL)")
        connection.execute("INSERT INTO probe (value) VALUES (1)")
        connection.commit()
        assert connection.execute("SELECT value FROM probe").fetchone() == (1,)


def test_qualified_source_digest_uses_shared_complete_allowlisted_inventory(tmp_path: Path) -> None:
    assert {
        "host/libexec/fwrouter/dataplane-common.sh",
        "host/libexec/fwrouter/dataplane-check.sh",
        "host/libexec/fwrouter/dataplane-apply.sh",
        "host/libexec/fwrouter/dataplane-rollback.sh",
    } <= set(isolation_bootstrap.QUALIFIED_SOURCE_FILES)
    launcher_path = Path(__file__).resolve().parents[2] / "tests/acceptance/launcher.py"
    launcher_spec = importlib.util.spec_from_file_location("fwrouter_acceptance_launcher", launcher_path)
    assert launcher_spec is not None and launcher_spec.loader is not None
    launcher = importlib.util.module_from_spec(launcher_spec)
    launcher_spec.loader.exec_module(launcher)
    expected_host_surface = set(launcher.KERNEL_SCRIPT_SOURCES) | {
        "backend/pyproject.toml",
        "tests/gates/requirements-ci.txt",
        "host/libexec/fwrouter/traffic-collect.sh",
    }
    for name in ("fv-az11-234", "runnervm123", "runner-1234"):
        assert isolation_bootstrap.hosted_node_name(name) and launcher.hosted_node_name(name)
    for name in ("", "gateway", "gateway.example", None, "runner-123.example", "runner-prod"):
        assert not isolation_bootstrap.hosted_node_name(name) and not launcher.hosted_node_name(name)
    from io import StringIO
    from unittest.mock import patch

    routes = "    |-- 10.1.123.45\n       /32 host LOCAL\n    |-- 10.1.123.255\n       /32 link BROADCAST\n"
    for check in (isolation_bootstrap.hosted_node_name, launcher.hosted_node_name):
        with patch.object(Path, "open", side_effect=lambda **kwargs: StringIO(routes)):
            assert check("ip-10-1-123-45")
            for name in ("ip-10-1-123-46", "ip-10-1-123-255", "ip-10-1-123-045",
                         "ip-10-1-256-45", "ip-10-1-123-45.example", "ip-192-168-0-1", "10.1.123.45"):
                assert not check(name)
        with patch.object(Path, "open", side_effect=PermissionError):
            assert not check("ip-10-1-123-45")
    assert set(isolation_bootstrap.QUALIFIED_SOURCE_FILES) == expected_host_surface
    source_paths = list(isolation_bootstrap.QUALIFIED_SOURCE_FILES)
    for root in isolation_bootstrap.QUALIFIED_SOURCE_ROOTS:
        source_paths.append(f"{root}/source.py")
    for relative in source_paths:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"source:{relative}".encode())
    pycache = tmp_path / "backend/tests/__pycache__/ignored.pyc"
    pycache.parent.mkdir(parents=True)
    pycache.write_bytes(b"generated")

    expected_paths = sorted(source_paths)
    expected = hashlib.sha256()
    for relative in expected_paths:
        expected.update(relative.encode("utf-8") + b"\0")
        expected.update((tmp_path / relative).read_bytes())

    assert isolation_bootstrap._qualified_source_digest(
        tmp_path, symlink_error="test source tree contains a symlink",
    ) == expected.hexdigest()

    changed_script = tmp_path / "host/libexec/fwrouter/dataplane-check.sh"
    changed_script.write_bytes(changed_script.read_bytes() + b"changed")
    assert isolation_bootstrap._qualified_source_digest(
        tmp_path, symlink_error="test source tree contains a symlink",
    ) != expected.hexdigest()

    linked_script = tmp_path / "host/libexec/fwrouter/dataplane-apply.sh"
    linked_script.unlink()
    linked_script.symlink_to(changed_script)
    with pytest.raises(RuntimeError, match="test source tree contains a symlink"):
        isolation_bootstrap._qualified_source_digest(
            tmp_path, symlink_error="test source tree contains a symlink",
        )


def test_isolated_host_observations_keep_external_source_probe_unavailable(
    mesh_ingress,
    isolated_host_observations,
) -> None:
    from fwrouter_api.services.external_source_observations import read_external_source_observations

    observation = read_external_source_observations("mesh")

    assert observation["ok"] is False
    assert observation["error_code"] == "EXTERNAL_SOURCE_PROBE_UNAVAILABLE"
    assert observation["items"] == []
    assert observation["local_identities"] == []
    assert observation["by_subject_id"] == {}


def test_qualified_docker_xray_copy_requires_inspected_reserved_container_and_owned_destination(
    tmp_path: Path,
) -> None:
    container_name = "native-xray-readback-test-0123456789ab"
    container_id = "a" * 64
    image_id = "sha256:" + "c" * 64
    profile = {"container_name": container_name, "suite_nonce": "0123456789abcdef" * 2,
               "image_id": image_id}
    command = ["docker", "cp", f"{container_id}:/etc/xray/config.json", str(tmp_path / "config.json")]
    inspected = SimpleNamespace(stdout=f"{container_id}\n")

    with (mock.patch.object(isolation_bootstrap, "QUALIFIED_DOCKER_XRAY_PROFILE", profile),
          mock.patch.object(isolation_bootstrap, "QUALIFIED_DOCKER_XRAY_FILE", "/workspace/backend/tests/test_xray_native_readback.py"),
          mock.patch.object(isolation_bootstrap, "_qualified_child_test_file",
                            return_value="/workspace/backend/tests/test_xray_native_readback.py"),
          mock.patch.object(subprocess, "run", return_value=inspected) as run):
        assert isolation_bootstrap._qualified_docker_xray_process_allowed((None, command, None, None))
        run.assert_called_once_with(
            ["docker", "inspect", "--format", "{{.Id}}", container_name],
            check=True, capture_output=True, text=True, timeout=5,
        )

        foreign_id_command = ["docker", "cp", f"{'b' * 64}:/etc/xray/config.json", str(tmp_path / "config.json")]
        assert not isolation_bootstrap._qualified_docker_xray_process_allowed(
            (None, foreign_id_command, None, None),
        )
        wrong_name_command = ["docker", "cp", "native-xray-readback-test-other:/etc/xray/config.json",
                              str(tmp_path / "config.json")]
        assert not isolation_bootstrap._qualified_docker_xray_process_allowed(
            (None, wrong_name_command, None, None),
        )
        wrong_source_command = ["docker", "cp", f"{container_id}:/etc/xray/other.json", str(tmp_path / "config.json")]
        assert not isolation_bootstrap._qualified_docker_xray_process_allowed(
            (None, wrong_source_command, None, None),
        )
        wrong_destination_command = ["docker", "cp", f"{container_id}:/etc/xray/config.json",
                                     "/etc/fwrouter/config.json"]
        assert not isolation_bootstrap._qualified_docker_xray_process_allowed(
            (None, wrong_destination_command, None, None),
        )


def test_qualified_docker_xray_allows_only_pinned_version_probe_and_confined_launch(tmp_path: Path) -> None:
    container_name = "native-xray-readback-test-0123456789ab"
    image_id = "sha256:" + "c" * 64
    nonce = "0123456789abcdef" * 2
    profile = {"container_name": container_name, "suite_nonce": nonce, "image_id": image_id}
    config = tmp_path / "config.json"
    config.write_text("{}", encoding="utf-8")
    labels = ["--label", "io.fwrouter.acceptance.owner=fwrouter-test-harness-v1",
              "--label", f"io.fwrouter.acceptance.run={nonce}"]
    launch = ["docker", "run", "--pull=never", "--detach", "--rm", "--network", "none",
              "--cpus=0.5", "--memory=128m", "--pids-limit=64", "--cap-drop=ALL",
              "--security-opt=no-new-privileges", "--user", "65534:65534", *labels,
              "--name", container_name, "-v", f"{config}:/etc/xray/config.json:ro",
              image_id, "run", "-config", "/etc/xray/config.json"]

    with (mock.patch.object(isolation_bootstrap, "QUALIFIED_DOCKER_XRAY_PROFILE", profile),
          mock.patch.object(isolation_bootstrap, "QUALIFIED_DOCKER_XRAY_FILE",
                            "/workspace/backend/tests/test_xray_native_readback.py"),
          mock.patch.object(isolation_bootstrap, "_qualified_child_test_file",
                            return_value="/workspace/backend/tests/test_xray_native_readback.py")):
        version_probe = ["docker", "run", "--pull=never", "--rm", "--network", "none",
                         image_id, "version"]
        assert isolation_bootstrap._qualified_docker_xray_process_allowed(
            (None, version_probe, None, None),
        )
        assert isolation_bootstrap._qualified_docker_xray_process_allowed((None, launch, None, None))
        isolation_bootstrap._deny_unsafe_python_capabilities(
            "subprocess.Popen", (None, version_probe, None, None),
        )
        isolation_bootstrap._deny_unsafe_python_capabilities(
            "subprocess.Popen", (None, launch, None, None),
        )

        rejected = [
            ["docker", "run", "--pull=always", "--rm", "--network", "none", image_id, "version"],
            ["docker", "run", "--pull=never", "--rm", "--network", "bridge", image_id, "version"],
            ["docker", "run", "--pull=never", "--rm", "--network", "none", "xray:latest", "version"],
            [*launch[:-3], "xray", "run", "-config", "/etc/xray/config.json"],
            [*launch[:21], f"{config}:/etc/xray/config.json:rw", *launch[22:]],
        ]
        for command in rejected:
            with pytest.raises(PermissionError, match="process execution"):
                isolation_bootstrap._deny_unsafe_python_capabilities(
                    "subprocess.Popen", (None, command, None, None),
                )
