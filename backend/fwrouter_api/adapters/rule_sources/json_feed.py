"""json+https://host/path accepts a JSON array or a single rules array in an object."""

import json

from .base import RuleSource, RulesSourceFetchError, RulesSourcePayload


def fetch(client, channel, url):
    text, metadata = client._fetch_one(channel=channel, url=url.split("+", 1)[1])
    try:
        values = json.loads(text)
    except (ValueError, RecursionError):
        values = None
    if isinstance(values, dict) and values.keys() == {"rules"}:
        values = values["rules"]
    if not isinstance(values, list) or not all(
        isinstance(value, str) and value.strip() and value.splitlines() == [value]
        and not value.strip().startswith("#") for value in values
    ):
        raise RulesSourceFetchError("RULES_SOURCE_INVALID_JSON", "Expected an array of single-line rules.")
    metadata.update(configured_url=url, source_kind="json")
    return RulesSourcePayload(client._normalize_values("\n".join(values)), [url], fetch_metadata=[metadata])


SOURCE = RuleSource("json", ("json+https",), fetch)
