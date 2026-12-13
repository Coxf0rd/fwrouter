"""Fixed read-only Xray usage exporter used by the FWRouter allowlist."""

from __future__ import annotations

import json
import os
import re
import select
import subprocess
import time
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


def _command_output(argv: list[str], *, timeout: float) -> bytes:
    """Stop reading and reap the fixed Docker command on timeout or overflow."""
    deadline = time.monotonic() + timeout
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0) as process:
        assert process.stdout is not None
        output = bytearray()
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                    raise TimeoutError("Xray counter read timed out.")
                chunk = process.stdout.read(min(65536, MAX_OUTPUT_BYTES + 1 - len(output)))
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > MAX_OUTPUT_BYTES:
                    raise ValueError("Xray counter output is too large.")
            if process.wait(timeout=max(0, deadline - time.monotonic())) != 0:
                raise ValueError("Xray counter command failed.")
            return bytes(output)
        finally:
            if process.poll() is None:
                process.kill()


def _read_runtime() -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", CONTAINER_NAME):
        return _failure()
    try:
        with CONFIG_PATH.open("rb") as stream:
            config_raw = stream.read(MAX_OUTPUT_BYTES + 1)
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
        epoch = _command_output(
            ["/usr/bin/docker", "inspect", "-f", "{{.State.StartedAt}}", CONTAINER_NAME], timeout=5,
        ).decode("utf-8").strip()
        if not epoch or epoch == "0001-01-01T00:00:00Z":
            return _failure(enabled=True)
        query = _command_output(
            ["/usr/bin/docker", "exec", CONTAINER_NAME, "xray", "api", "statsquery",
             f"--server={api_server}", "--pattern=user>>>", "--reset=false"], timeout=8,
        )
        stats_payload = json.loads(query)
        stats = stats_payload.get("stat", stats_payload.get("stats")) if isinstance(stats_payload, dict) else None
        if not isinstance(stats, list):
            return _failure(enabled=True)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return _failure(enabled=True)

    values: dict[str, int] = {}
    for item in stats:
        if not isinstance(item, dict) or not str(item.get("name") or "").startswith("user>>>"):
            continue
        # A present protobuf counter may omit its default zero value. An
        # absent counter, by contrast, was never observed.
        raw = item.get("value", 0)
        if type(raw) is not int and not (isinstance(raw, str) and re.fullmatch(r"[0-9]{1,19}", raw)):
            return _failure(enabled=True)
        value = int(raw)
        if value < 0 or value >= 2**63 or item["name"] in values:
            return _failure(enabled=True)
        values[item["name"]] = value

    samples = []
    for email, subject_id in users:
        down = f"user>>>{email}>>>traffic>>>downlink"
        up = f"user>>>{email}>>>traffic>>>uplink"
        if down not in values or up not in values:
            return _failure(enabled=True)
        samples.append({
            "counter_key": f"xray:subject:{subject_id}",
            "subject_id": subject_id,
            "path": "vpn",
            "rx_bytes": values[down],
            "tx_bytes": values[up],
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
