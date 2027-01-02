"""Small immutable input snapshots shared by fw-metrics adapters."""
from __future__ import annotations

import os
import re
import stat
from datetime import UTC, datetime

from fwrouter_api.adapters.dns_events_contract import MAX_BATCH_BYTES, decode_dns_events_json


def snapshot(path: str, *, limit: int = MAX_BATCH_BYTES) -> tuple[bytes, datetime]:
    # Open a descriptor first so substitution, special files and growth cannot
    # turn a size check into an unbounded or blocking read.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("Invalid snapshot file")
        data = stream.read(limit + 1)
        after = os.stat(path, follow_symlinks=False)
        if (len(data) != info.st_size or not os.path.samestat(info, after)
                or info.st_mtime_ns != after.st_mtime_ns or info.st_ctime_ns != after.st_ctime_ns):
            raise ValueError("Snapshot changed")
        return data, datetime.fromtimestamp(info.st_mtime, UTC)


def runtime_counters(path: str, *, max_age: float = 120) -> tuple[dict | None, dict | None]:
    """Accept aggregate observations without access to controller credentials or nft."""
    if not path:
        return None, None
    try:
        raw, sampled = snapshot(path, limit=4096)
        if not 0 <= (datetime.now(UTC) - sampled).total_seconds() < max_age:
            return None, None
        values = decode_dns_events_json(raw)
        def observation(source: str, **fields: str) -> dict | None:
            epoch = values.get(source + "_epoch")
            counters = {field: values.get(key) for field, key in fields.items()}
            if (not isinstance(epoch, str) or not re.fullmatch("[0-9a-f]{64}", epoch)
                    or any(type(n) is not int or not 0 <= n < 2**64 for n in counters.values())):
                return None
            return {**counters, "epoch": epoch, "sampled": sampled.isoformat()}

        return (observation("direct", forwarded="direct_forwarded_bytes"),
                observation("vpn", download="vpn_download_bytes", upload="vpn_upload_bytes"))
    except (OSError, ValueError, OverflowError):
        return None, None
