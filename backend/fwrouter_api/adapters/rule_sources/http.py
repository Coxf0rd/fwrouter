"""Line-oriented rules feeds."""

from .base import RuleSource, RulesSourcePayload


def fetch(client, channel, url):
    text, metadata = client._fetch_one(channel=channel, url=url)
    return RulesSourcePayload(client._normalize_values(text), [url], fetch_metadata=[metadata])


SOURCE = RuleSource("http", ("http", "https"), fetch)
