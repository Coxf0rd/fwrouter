#!/bin/sh
set -eu
umask 077

BASE_URL="${FWROUTER_BASE_URL:-http://127.0.0.1:5000/api/v2}"
STATE_ROOT="${FWROUTER_STATE_ROOT:-/var/lib/fwrouter-v2}"
OUT_ROOT="${1:-/tmp/fwrouter-diagnostics}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"

# Collect only bounded metadata. API bodies, logs, database rows and runtime
# configurations can contain credentials and identities.
mkdir -p "$OUT_ROOT"
OUT_DIR="$(mktemp -d "$OUT_ROOT/$STAMP.XXXXXX")"
ARCHIVE_PATH="$OUT_DIR.tar.gz"
REPORT="$OUT_DIR/summary.txt"

note() {
    printf '%s\n' "$*" >>"$REPORT"
}

service_state() {
    state="$(systemctl is-active "$1" 2>/dev/null || true)"
    case "$state" in
        active|inactive|failed|activating|deactivating|reloading|unknown) ;;
        *) state=unavailable ;;
    esac
    note "service $1: $state"
}

http_status() {
    code="$(curl -s -o /dev/null --max-time 5 -w '%{http_code}' "$BASE_URL$2" 2>/dev/null || true)"
    case "$code" in
        [0-9][0-9][0-9]) ;;
        *) code=unavailable ;;
    esac
    note "endpoint $1: $code"
}

file_presence() {
    if [ -f "$STATE_ROOT/$2" ]; then
        note "file $1: present"
    else
        note "file $1: absent"
    fi
}

note "FWRouter diagnostics $STAMP"
service_state fwrouter-api.service
service_state fwrouter-mihomo.service
service_state fwrouter-xray.service
http_status health /health
http_status runtime /runtime
http_status xray /xray
file_presence applied-manifest generated/dataplane/applied-manifest.json
file_presence mihomo-contours generated/mihomo/contours.json
file_presence mihomo-config generated/mihomo/config.yaml
file_presence xray-bindings xray/fwrouter-bindings.json
file_presence xray-config xray/config.json
note "Configuration contents, API bodies and logs are omitted."

tar -czf "$ARCHIVE_PATH" -C "$OUT_DIR" summary.txt
echo "Diagnostics directory: $OUT_DIR"
echo "Diagnostics archive: $ARCHIVE_PATH"
