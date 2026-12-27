#!/bin/sh
set -eu

STATE_ROOT="${1:-/var/lib/fwrouter-v2}"
LOG_ROOT="${2:-/var/log/fwrouter}"
RUN_ROOT="${3:-/run/fwrouter-v2}"

mkdir -p \
  "$STATE_ROOT/cache" \
  "$STATE_ROOT/generated/dataplane" \
  "$STATE_ROOT/jobs" \
  "$STATE_ROOT/last-good/dataplane" \
  "$STATE_ROOT/last-good/rules" \
  "$STATE_ROOT/rules" \
  "$STATE_ROOT/state" \
  "$LOG_ROOT/operational" \
  "$LOG_ROOT/technical" \
  "$RUN_ROOT"

# The host preflight runs this helper before importing the API. Only
# provision directories for implementations shipped in this application.
# Residual state for a removed component belongs to its recovery owner.
ADAPTERS="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)/fwrouter_api/adapters"
if [ -f "$ADAPTERS/mihomo_http.py" ] && [ ! -L "$ADAPTERS/mihomo_http.py" ]; then
  mkdir -p "$STATE_ROOT/generated/mihomo" "$STATE_ROOT/last-good/mihomo" "$STATE_ROOT/mihomo"
fi
if [ -f "$ADAPTERS/xray_real.py" ] && [ ! -L "$ADAPTERS/xray_real.py" ]; then
  mkdir -p "$STATE_ROOT/xray" "$LOG_ROOT/xray"
fi

# Keep persistent control-plane state private across fresh installs and upgrades.
chmod 0700 "$STATE_ROOT"
if [ -f "$STATE_ROOT/fwrouter.db" ]; then
  chmod 0600 "$STATE_ROOT/fwrouter.db"
fi
for sidecar in "$STATE_ROOT/fwrouter.db-wal" "$STATE_ROOT/fwrouter.db-shm"; do
  if [ -f "$sidecar" ]; then
    chmod 0600 "$sidecar"
  fi
done
if [ -d "$STATE_ROOT/backups" ]; then
  chmod 0700 "$STATE_ROOT/backups"
  find "$STATE_ROOT/backups" -maxdepth 1 -type f -exec chmod 0600 {} +
fi

touch "$STATE_ROOT/rules/.gitkeep"
touch "$STATE_ROOT/jobs/.gitkeep"
touch "$STATE_ROOT/cache/.gitkeep"
touch "$STATE_ROOT/state/.gitkeep"
touch "$STATE_ROOT/generated/dataplane/.gitkeep"

echo "Bootstrapped FWRouter state roots:"
echo "  STATE_ROOT=$STATE_ROOT"
echo "  LOG_ROOT=$LOG_ROOT"
echo "  RUN_ROOT=$RUN_ROOT"
