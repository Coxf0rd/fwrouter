"""Add a reviewed protocol module and its INTEGRATION here. No Core edits required."""

from .base import ProtocolIntegration
from .hysteria2 import INTEGRATION as HYSTERIA2
from .shadowsocks2022 import INTEGRATION as SHADOWSOCKS2022
from .trojan import INTEGRATION as TROJAN
from .vless import INTEGRATION as VLESS_REALITY
from .wireguard import INTEGRATION as WIREGUARD
from fwrouter_api.core.private import load_family
from ..registry import AdapterContractError


_BUILTIN_PROTOCOL_INTEGRATIONS: tuple[ProtocolIntegration, ...] = (
    VLESS_REALITY,
    HYSTERIA2,
    TROJAN,
    SHADOWSOCKS2022,
    WIREGUARD,
)

# Private modules export one ProtocolIntegration as INTEGRATION, or a tuple
# under the same name. The public catalog remains complete without them.
PROTOCOL_INTEGRATIONS: tuple[ProtocolIntegration, ...] = (
    *_BUILTIN_PROTOCOL_INTEGRATIONS,
    *load_family("protocol"),
)
if not all(isinstance(item, ProtocolIntegration) for item in PROTOCOL_INTEGRATIONS):
    raise AdapterContractError("ADAPTER_REGISTRATION_INVALID")
