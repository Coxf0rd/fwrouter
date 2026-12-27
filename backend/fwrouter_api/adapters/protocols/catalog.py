"""Add a reviewed protocol module and its INTEGRATION here. No Core edits required."""

from .base import ProtocolIntegration
from .hysteria2 import INTEGRATION as HYSTERIA2
from .shadowsocks2022 import INTEGRATION as SHADOWSOCKS2022
from .trojan import INTEGRATION as TROJAN
from .vless import INTEGRATION as VLESS_REALITY
from .wireguard import INTEGRATION as WIREGUARD


PROTOCOL_INTEGRATIONS: tuple[ProtocolIntegration, ...] = (
    VLESS_REALITY,
    HYSTERIA2,
    TROJAN,
    SHADOWSOCKS2022,
    WIREGUARD,
)
