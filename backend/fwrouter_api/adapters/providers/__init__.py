"""Register reviewed PROVIDER definitions here. Keep the fallback explicit."""

from . import stealthsurf

DEFAULT_PROVIDER = stealthsurf.PROVIDER
PROVIDERS = (DEFAULT_PROVIDER,)
