from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

import pytest


TOOL = Path(__file__).parents[1] / "qualify_recovery.py"
sys.path.insert(0, str(TOOL.parent))
try:
    SPEC = importlib.util.spec_from_file_location("fwrouter_qualify_recovery", TOOL)
    assert SPEC and SPEC.loader
    qualify = importlib.util.module_from_spec(SPEC)
    SPEC.loader.exec_module(qualify)
finally:
    sys.path.pop(0)


def test_hosted_run_identity_accepts_bounded_github_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", "Coxf0rd/fwrouter")
    monkeypatch.setenv("GITHUB_RUN_ID", "123456789")
    assert qualify._hosted_run_identity({"repository": "Coxf0rd/fwrouter"}) == (
        "Coxf0rd/fwrouter", "123456789"
    )


@pytest.mark.parametrize(
    ("repository", "run_id"),
    [
        ("", "123"),
        ("Coxf0rd", "123"),
        ("Coxf0rd/fwrouter", ""),
        ("Coxf0rd/fwrouter", "0"),
        ("Coxf0rd/fwrouter", "12.3"),
    ],
)
def test_hosted_run_identity_rejects_malformed_github_context(
    monkeypatch: pytest.MonkeyPatch, repository: str, run_id: str
) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", repository)
    monkeypatch.setenv("GITHUB_RUN_ID", run_id)
    with pytest.raises(qualify.recovery.RecoveryError, match="GitHub identity is invalid"):
        qualify._hosted_run_identity({})


def test_hosted_run_identity_rejects_cross_repository_aggregate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", "Coxf0rd/fwrouter")
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    with pytest.raises(qualify.recovery.RecoveryError, match="repository does not match"):
        qualify._hosted_run_identity({"repository": "other/fwrouter"})


def test_hosted_run_identity_rejects_non_object_aggregate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", "Coxf0rd/fwrouter")
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    with pytest.raises(qualify.recovery.RecoveryError, match="must be a JSON object"):
        qualify._hosted_run_identity([])
