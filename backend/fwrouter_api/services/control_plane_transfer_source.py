from __future__ import annotations

import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fwrouter_api.services.artifacts import decode_artifact_json, open_regular_artifact
from fwrouter_api.services.control_plane_transfer_common import _state_from_snapshot, _transfer_dir


def _resolve_transfer_snapshot_path(file_path: str) -> Path:
    root = _transfer_dir()
    candidate = Path(file_path)
    if not candidate.is_absolute():
        candidate = root / candidate
    if candidate.parent != root or candidate.name in ("", ".", "..") or candidate.is_symlink():
        raise ValueError("Snapshot must be a regular file directly inside the transfer directory.")
    return candidate


def _load_snapshot_file(path: Path) -> tuple[dict[str, Any], os.stat_result]:
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("Invalid snapshot file type.")
    with open_regular_artifact(path, maximum_bytes=before.st_size) as stream:
        info = os.fstat(stream.fileno())
        if (not os.path.samestat(info, before) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise ValueError("Snapshot file must be private and owned by this service.")
        loaded = decode_artifact_json(stream.read(info.st_size + 1))
    if not isinstance(loaded, dict):
        raise ValueError("Snapshot file must contain a JSON object.")
    return loaded, info


def resolve_control_plane_snapshot_source(
    *,
    snapshot: dict[str, Any] | None = None,
    file_path: str | None = None,
) -> dict[str, Any]:
    if isinstance(snapshot, dict) and snapshot:
        return {
            "ok": True,
            "snapshot": snapshot,
            "source": {
                "kind": "payload",
                "file_path": None,
            },
        }

    if not file_path:
        return {
            "ok": False,
            "error": {
                "code": "CONTROL_PLANE_SNAPSHOT_SOURCE_REQUIRED",
                "message": "Provide either snapshot payload or file_path.",
            },
        }

    try:
        resolved = _resolve_transfer_snapshot_path(file_path)
    except (ValueError, OSError, RecursionError):
        return {
            "ok": False,
            "error": {
                "code": "CONTROL_PLANE_SNAPSHOT_FILE_PATH_INVALID",
                "message": "Snapshot path is invalid or unavailable.",
            },
        }

    if not resolved.exists() or not resolved.is_file():
        return {
            "ok": False,
            "error": {
                "code": "CONTROL_PLANE_SNAPSHOT_FILE_NOT_FOUND",
                "message": f"Snapshot file was not found: {resolved}",
            },
        }

    try:
        loaded, info = _load_snapshot_file(resolved)
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "error": {
                "code": "CONTROL_PLANE_SNAPSHOT_FILE_INVALID_JSON",
                "message": f"Snapshot file is not valid JSON: {exc}",
            },
        }
    except (ValueError, OSError, RecursionError):
        return {
            "ok": False,
            "error": {
                "code": "CONTROL_PLANE_SNAPSHOT_FILE_INVALID",
                "message": "Snapshot file is unsafe, changed or invalid.",
            },
        }

    return {
        "ok": True,
        "snapshot": loaded,
        "source": {
            "kind": "file",
            "file_path": str(resolved),
            "file_name": resolved.name,
            "size_bytes": info.st_size,
            "modified_at": datetime.fromtimestamp(info.st_mtime, tz=UTC)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z"),
        },
    }


def list_control_plane_snapshot_files() -> dict[str, Any]:
    snapshots: list[dict[str, Any]] = []
    root = _transfer_dir()
    for path in root.glob("control-plane-snapshot.*.json"):
        item: dict[str, Any] = {"file_name": path.name, "file_path": str(path)}
        try:
            snapshot, info = _load_snapshot_file(path)
        except (OSError, ValueError, RecursionError):
            item["read_error"] = "Snapshot is unavailable or invalid."
            snapshots.append(item)
            continue
        item["size_bytes"] = info.st_size
        item["modified_at"] = datetime.fromtimestamp(info.st_mtime, tz=UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        state = _state_from_snapshot(snapshot)
        item.update(
            {
                "snapshot_version": snapshot.get("snapshot_version"),
                "exported_at": snapshot.get("exported_at"),
                "subjects_count": len(state["subjects"]) if isinstance(state.get("subjects"), list) else 0,
                "servers_count": len(state["servers"]) if isinstance(state.get("servers"), list) else 0,
                "include_secrets": bool(
                    ((snapshot.get("export_options") if isinstance(snapshot.get("export_options"), dict) else {}) or {}).get("include_secrets")
                ),
                "warnings_count": len(snapshot["warnings"]) if isinstance(snapshot.get("warnings"), list) else 0,
            }
        )
        snapshots.append(item)
    return {
        "snapshots": sorted(snapshots, key=lambda item: item.get("modified_at", ""), reverse=True),
        "transfer_dir": str(root),
    }

