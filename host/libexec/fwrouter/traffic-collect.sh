#!/bin/sh
# Diagnostic only. Neither Core nor the installed timer runs this reader.
set -eu
publisher=/opt/fw-metrics/integrations/fw-metrics/host/publish.py
if [ "$#" -ne 0 ] || [ ! -f "$publisher" ]; then
    printf '%s\n' '{"source_complete":false,"status":"unavailable"}'
    exit 1
fi
exec /usr/bin/python3 -I -B "$publisher" --print-counters
