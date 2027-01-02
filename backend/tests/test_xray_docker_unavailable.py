from __future__ import annotations

import subprocess

import pytest

from fwrouter_api.adapters import xray_real
from fwrouter_api.adapters.xray_common import XrayApplyResult


class _ReadableSelector:
    def register(self, *_args):
        pass

    def get_map(self):
        return {1: object()}

    def select(self, _timeout):
        return [(object(), object())]

    def unregister(self, *_args):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_xray_docker_cli_missing_returns_typed_failure_for_normal_and_archive_paths(monkeypatch, tmp_path):
    monkeypatch.setattr(xray_real, "DOCKER_CLI_STATE_DIR", tmp_path)

    def missing_cli(*_args, **_kwargs):
        raise FileNotFoundError("sensitive executable path")

    monkeypatch.setattr(xray_real.subprocess, "run", missing_cli)
    monkeypatch.setattr(xray_real.subprocess, "Popen", missing_cli)
    adapter = xray_real.RealXrayAdapter(compose_path=tmp_path / "compose.yml")

    normal = adapter._default_runner("compose_ps", {})
    archive = adapter._default_runner("runtime_config_archive", {"container_id": "a" * 64})

    for result in (normal, archive):
        assert isinstance(result, XrayApplyResult)
        assert result.ok is False
        assert result.error_code == "XRAY_CONTAINER_UNAVAILABLE"
        assert "sensitive executable path" not in repr(result)


def test_xray_archive_decode_failure_has_bounded_cleanup_and_no_cleanup_error(monkeypatch, tmp_path):
    class Stream:
        closed = False

        def fileno(self):
            return 91

        def read(self, _size):
            raise UnicodeDecodeError("utf-8", b"\\xff", 0, 1, "invalid byte")

        def close(self):
            self.closed = True
            raise OSError("sensitive cleanup path")

    class Process:
        def __init__(self):
            self.stdout = Stream()
            self.kills = 0
            self.wait_timeouts = []

        def poll(self):
            return None

        def kill(self):
            self.kills += 1
            raise OSError("sensitive kill path")

        def wait(self, *, timeout):
            self.wait_timeouts.append(timeout)
            raise subprocess.TimeoutExpired("docker", timeout)

    process = Process()
    monkeypatch.setattr(xray_real, "DOCKER_CLI_STATE_DIR", tmp_path)
    monkeypatch.setattr(xray_real.subprocess, "Popen", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(xray_real.selectors, "DefaultSelector", _ReadableSelector)
    result = xray_real.RealXrayAdapter(compose_path=tmp_path / "compose.yml")._default_runner(
        "runtime_config_archive", {"container_id": "a" * 64},
    )

    assert result.ok is False
    assert result.error_code == "XRAY_RUNTIME_CONFIG_READ_FAILED"
    assert result.details == {"action": "runtime_config_archive"}
    assert process.kills == 1
    assert process.wait_timeouts == [1]
    assert process.stdout.closed is True


@pytest.mark.parametrize("case", ["success", "timeout", "overflow"])
def test_split_xray_archive_bounds_without_process_execution(monkeypatch, tmp_path, case):
    from io import BytesIO
    from types import SimpleNamespace

    class Process:
        def __init__(self):
            self.stdout = BytesIO(b"a" * (4 * 1024 * 1024 + 1) if case == "overflow" else b"archive")
            self.killed = False
            self.waited = False

        def poll(self):
            return None

        def kill(self):
            self.killed = True

        def wait(self, *, timeout):
            assert 0 < timeout <= 5
            self.waited = True
            return -9 if self.killed else 0

    process = Process()
    if case == "timeout":
        ticks = iter((0.0, 6.0))
        monkeypatch.setattr(xray_real, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(xray_real.subprocess, "Popen", lambda *a, **k: process)
    monkeypatch.setattr(xray_real.selectors, "DefaultSelector", _ReadableSelector)
    result = xray_real.RealXrayAdapter(compose_path=tmp_path / "compose.yml")._default_runner(
        "runtime_config_archive", {"container_id": "a" * 64},
    )
    assert process.stdout.closed and process.waited
    assert process.killed is (case != "success")
    assert result.ok is (case == "success")
    if result.ok:
        assert result.details == {"archive_bytes": b"archive"}
    else:
        expected = "XRAY_RUNTIME_READBACK_TIMEOUT" if case == "timeout" else "XRAY_RUNTIME_CONFIG_TOO_LARGE"
        assert result.error_code == expected
        assert "archive_bytes" not in result.details
