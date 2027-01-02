"""Pure validation of identity observations shared by optional adapters."""

from datetime import datetime
import re


def listed_container_id(output: object) -> str | None:
    """Compose must identify exactly one container, including when scaled."""
    value = output.strip() if isinstance(output, str) else ""
    return value if re.fullmatch(r"[a-f0-9]{12,64}", value) else None


def matches_container_id(identity: str, listed: str) -> bool:
    return bool(re.fullmatch(r"[a-f0-9]{64}", identity)) and identity.startswith(listed)


def running_container(running: str, started: str) -> bool:
    """Docker reports UTC RFC3339 timestamps with optional nanoseconds."""
    if running != "true" or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.][0-9]{1,9})?Z", started,
    ):
        return False
    try:
        return datetime.fromisoformat(started[:-1] + "+00:00").year > 1
    except ValueError:
        return False
