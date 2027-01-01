from __future__ import annotations

from fwrouter_api.core.config import Settings
from fwrouter_api.main import run
from fwrouter_api.services.event_contract import sanitize_value


def test_removed_environment_keys_are_not_settings(monkeypatch) -> None:
    monkeypatch.setenv("FWROUTER_BIND_HOST", "0.0.0.0")
    monkeypatch.setenv("FWROUTER_BIND_PORT", "9000")
    monkeypatch.setenv("FWROUTER_DATABASE_URL", "sqlite:///unused.db")
    settings = Settings(_env_file=None)

    assert not hasattr(settings, "bind_host")
    assert not hasattr(settings, "bind_port")
    assert not hasattr(settings, "database_url")
    assert not hasattr(settings, "paths_override")


def test_launcher_uses_fixed_loopback_binding(monkeypatch) -> None:
    observed: dict[str, object] = {}

    def fake_run(*args, **kwargs) -> None:
        observed.update(kwargs)

    monkeypatch.setattr("fwrouter_api.main.uvicorn.run", fake_run)
    run()

    assert observed["host"] == "127.0.0.1"
    assert observed["port"] == 5000


def test_private_provider_environment_values_are_ignored(monkeypatch) -> None:
    monkeypatch.setenv("FWROUTER_EXAMPLE_API_KEY", "must-not-be-read")
    monkeypatch.setenv("FWROUTER_EXAMPLE_CONFIG_ID", "731")
    settings = Settings(_env_file=None)
    assert not hasattr(settings, "example_api_key")
    assert not hasattr(settings, "example_config_id")

def test_existing_api_key_and_bearer_redaction_remains_active() -> None:
    redacted = sanitize_value({
        "api_key": "synthetic-key-value",
        "authorization": "Bearer synthetic-bearer-value",
    })

    assert redacted == {
        "api_key": "[REDACTED]",
        "authorization": "[REDACTED]",
    }
