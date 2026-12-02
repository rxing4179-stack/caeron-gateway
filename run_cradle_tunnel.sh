#!/usr/bin/env bash
set -euo pipefail

LOG_FILE="/tmp/cradle-tunnel.log"
rm -f "$LOG_FILE"
touch "$LOG_FILE"

/usr/local/bin/cloudflared tunnel --no-autoupdate --protocol http2 --url http://127.0.0.1:8080 >> "$LOG_FILE" 2>&1 &
CF_PID=$!

cleanup() {
  kill "$CF_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

while kill -0 "$CF_PID" 2>/dev/null; do
  sleep 10
  if grep -qE "Unauthorized: Tunnel not found|Tunnel not found" "$LOG_FILE" 2>/dev/null; then
    echo "[$(date -Is)] Detected expired quick tunnel, triggering restart..." >> "$LOG_FILE"
    kill "$CF_PID" 2>/dev/null || true
    sleep 1
    exit 1
  fi
done

wait "$CF_PID"
