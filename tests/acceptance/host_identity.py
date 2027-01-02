"""OS identity checks shared by the hosted launcher and native test bootstrap."""
from __future__ import annotations

import ipaddress
from pathlib import Path
import re


_HOSTED_NODE = re.compile(r"(?:fv-az[0-9]+-[0-9]+|runner(?:vm)?-?(?=[a-z0-9]*[0-9])[a-z0-9]{1,48})", re.ASCII)


def hosted_node_name(value: object) -> bool:
    """This is only one part of admission. Never consult DNS or caller labels."""
    if not isinstance(value, str) or not value.isascii():
        return False
    if _HOSTED_NODE.fullmatch(value.lower()):
        return True
    # Address-derived names must match a local /32 in this network namespace.
    # An address mentioned only as a route or broadcast is not a host identity.
    if not re.fullmatch(r"ip-10(?:-[0-9]{1,3}){3}", value):
        return False
    try:
        address = ipaddress.IPv4Address(value[3:].replace("-", "."))
        with Path("/proc/net/fib_trie").open(encoding="ascii") as routes:
            for line in routes:
                if line.strip() == f"|-- {address}" and next(routes, "").strip() == "/32 host LOCAL":
                    return True
    except (OSError, ValueError):
        return False
    return False
