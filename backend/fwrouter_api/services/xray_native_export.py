"""Fixed read-only Xray usage exporter used by the FWRouter allowlist."""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


CONFIG_PATH = Path(os.environ.get("FWROUTER_XRAY_CONFIG", "/var/lib/fwrouter-v2/xray/config.json"))
CONTAINER_NAME = os.environ.get("FWROUTER_XRAY_CONTAINER_NAME", "fwrouter-xray")
MAX_OUTPUT_BYTES = 512 * 1024


def _failure(*, enabled: bool | None = None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "complete": False,
        "enabled": enabled,
        "traffic_samples": [],
    }


def _read_runtime() -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", CONTAINER_NAME):
        return _failure()
    try:
        config_raw = CONFIG_PATH.read_bytes()
        if len(config_raw) > MAX_OUTPUT_BYTES:
            return _failure()
        config = json.loads(config_raw)
    except (OSError, ValueError, json.JSONDecodeError):
        return _failure(enabled=None)
    if not isinstance(config, dict):
        return _failure()

    api_tag = str((config.get("api") or {}).get("tag") or "fwrouter-api")
    api_servers = [
        f"{item.get('listen') or '127.0.0.1'}:{item.get('port') or 10085}"
        for item in config.get("inbounds", [])
        if isinstance(item, dict) and str(item.get("tag") or "") == api_tag
    ]
    api_server = api_servers[0] if api_servers else "127.0.0.1:10085"
    if len(api_server) > 160 or not re.fullmatch(r"[A-Za-z0-9_.:\[\]-]+", api_server):
        return _failure()

    users: list[tuple[str, str]] = []
    for inbound in config.get("inbounds", []):
        if not isinstance(inbound, dict) or inbound.get("protocol") != "vless":
            continue
        settings = inbound.get("settings") if isinstance(inbound.get("settings"), dict) else {}
        for client in settings.get("clients", []):
            if not isinstance(client, dict):
                continue
            email = str(client.get("email") or "")
            client_id = str(client.get("id") or "")
            if not email or not client_id:
                continue
            binding = client.get("fwrouterBinding")
            subject_id = str(binding.get("subject_id") or "") if isinstance(binding, dict) else ""
            users.append((email, subject_id or f"xray:{client_id}"))
    if not users:
        return {**_failure(enabled=True), "complete": True, "traffic_samples": []}

    try:
        inspect = subprocess.run(
            ["/usr/bin/docker", "inspect", "-f", "{{.State.StartedAt}}", CONTAINER_NAME],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return _failure(enabled=True)
    epoch = inspect.stdout.strip()
    if inspect.returncode != 0 or not epoch or epoch == "0001-01-01T00:00:00Z":
        return _failure(enabled=True)

    try:
        query = subprocess.run(
            ["/usr/bin/docker", "exec", CONTAINER_NAME, "xray", "api", "statsquery",
             f"--server={api_server}", "--pattern=user>>>", "--reset=false"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return _failure(enabled=True)
    if query.returncode != 0 or len(query.stdout.encode("utf-8")) > MAX_OUTPUT_BYTES:
        return _failure(enabled=True)
    try:
        stats_payload = json.loads(query.stdout)
        stats = stats_payload.get("stat", stats_payload.get("stats")) if isinstance(stats_payload, dict) else None
        if not isinstance(stats, list):
            return _failure(enabled=True)
    except (ValueError, json.JSONDecodeError):
        return _failure(enabled=True)

    values: dict[str, int] = {}
    for item in stats:
        if not isinstance(item, dict) or not str(item.get("name") or "").startswith("user>>>"):
            continue
        try:
            value = int(item.get("value") or 0)
        except (TypeError, ValueError):
            return _failure(enabled=True)
        if value < 0:
            return _failure(enabled=True)
        values[str(item["name"])] = value

    samples = []
    for email, subject_id in users:
        samples.append({
            "counter_key": f"xray:subject:{subject_id}",
            "subject_id": subject_id,
            "path": "vpn",
            "rx_bytes": values.get(f"user>>>{email}>>>traffic>>>downlink", 0),
            "tx_bytes": values.get(f"user>>>{email}>>>traffic>>>uplink", 0),
            "counter_epoch": epoch,
        })
    return {
        "schema_version": 1,
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "complete": True,
        "enabled": True,
        "counter_epoch": epoch,
        "traffic_samples": samples,
    }


if __name__ == "__main__":
    print(json.dumps(_read_runtime(), separators=(",", ":"), ensure_ascii=True))
