#!/usr/bin/env bash
# bash stays PID 1, because it reaps the processes a worker leaves behind, and python does not.
set -eu

letapis-extract --config "${LETAPIS_EXTRACT_CONFIG:-/app/config.yaml}" run &
service=$!
trap 'kill -TERM "$service" 2>/dev/null || true' TERM INT

# A trapped signal ends the first wait; the second one waits for the service itself.
status=0
wait "$service" || status=$?
if kill -0 "$service" 2>/dev/null; then
    wait "$service" || status=$?
fi
exit "$status"
