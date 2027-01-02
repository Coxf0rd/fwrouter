from __future__ import annotations

from pathlib import Path

import pytest
from _test_support import presentation_test_tokens
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from fwrouter_api.services import api_client_registry as registry
from fwrouter_api.services import presentation_client_list_admission as admission


def _test_app():
    app = FastAPI()

    @app.post("/write")
    def write(request: Request):
        with admission.verified_presentation_write(request):
            admission.require_presentation_write_grant()
            return {"ok": True}

    return app


def test_scoped_presentation_grant_is_request_bound_and_revoked(monkeypatch, tmp_path: Path):
    token = presentation_test_tokens(monkeypatch, tmp_path)["write"]
    client = TestClient(_test_app(), client=("127.0.0.1", 45678),
                        headers={"Host": "router.example.test"})

    with client:
        accepted = client.post(
            "/write", headers={"Authorization": f"Bearer {token}",
                               "Origin": "https://router.example.test"},
        )
        assert accepted.status_code == 200
        with pytest.raises(admission.PresentationAdmissionError, match="PRESENTATION_WRITE_ADMISSION_REQUIRED"):
            admission.require_presentation_write_grant()


@pytest.mark.parametrize("damage", ["symlink", "group_readable", "duplicate_key"])
def test_invalid_selector_denies_presentation_grant(monkeypatch, tmp_path: Path, damage: str):
    token = presentation_test_tokens(monkeypatch, tmp_path)["write"]
    selector = registry.SELECTOR_PATH
    assert registry.selector_mode()[0] == "registry"
    if damage == "symlink":
        target = tmp_path / "real-selector"
        selector.rename(target)
        selector.symlink_to(target)
    elif damage == "group_readable":
        selector.chmod(0o640)
    else:
        selector.write_text(
            '{"schema_version":2,"schema_version":2,"provider":"client_registry_v1"}',
            encoding="utf-8",
        )
    with TestClient(_test_app(), headers={"Host": "router.example.test"}) as client:
        with pytest.raises(admission.PresentationAdmissionError, match="PRESENTATION_AUTH_CONFIG_UNAVAILABLE"):
            client.post("/write", headers={"Authorization": f"Bearer {token}",
                                           "Origin": "https://router.example.test"})
