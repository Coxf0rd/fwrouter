"""Add a reviewed module with SOURCE and register it here. URLs select data only."""

from . import git, http, json_feed
from .base import RuleSources
from fwrouter_api.core.private import load_family

SOURCES = RuleSources((http.SOURCE, git.SOURCE, json_feed.SOURCE, *load_family("rules.source")))
