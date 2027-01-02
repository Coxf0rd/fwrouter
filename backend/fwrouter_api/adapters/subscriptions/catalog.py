"""Detector order determines the format. Rank selects among parsed responses."""
from . import formats
from .base import SubscriptionFormat
from fwrouter_api.core.private import load_family


def registrations(*, read_wireguard, read_clash, read_uri_lines, read_base64, read_json):
    return (
        SubscriptionFormat("wireguard_ini", formats.wireguard, read_wireguard, 20),
        SubscriptionFormat("clash_yaml", formats.clash, read_clash, 20),
        SubscriptionFormat("plain_uri_lines", formats.uri_lines, read_uri_lines, 40),
        SubscriptionFormat("base64_subscription", formats.encoded, read_base64, 40),
        SubscriptionFormat("json_profile", formats.json_profile, read_json, 30),
        *load_family("subscription"),
    )
