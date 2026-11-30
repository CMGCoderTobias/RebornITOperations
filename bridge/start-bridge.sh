#!/usr/bin/env bash
set -euo pipefail

: "${REBORN_BRIDGE_TOKEN:?Set a temporary phone-to-bridge token}"
: "${REBORN_MOBILE_TOKEN:?Set the scoped Reborn mobile credential for this host}"
export REBORN_MOBILE_API_URL="${REBORN_MOBILE_API_URL:-http://127.0.0.1:8743}"
export REBORN_BRIDGE_PORT="${REBORN_BRIDGE_PORT:-8765}"
export REBORN_BRIDGE_BIND="${REBORN_BRIDGE_BIND:-127.0.0.1}"
export REBORN_BRIDGE_AUTOSTART="${REBORN_BRIDGE_AUTOSTART:-1}"

cleanup() { adb reverse --remove "tcp:${REBORN_BRIDGE_PORT}" >/dev/null 2>&1 || true; }
trap cleanup EXIT INT TERM
if [[ "${REBORN_BRIDGE_AUTOSTART}" == "1" ]]; then
  adb reverse "tcp:${REBORN_BRIDGE_PORT}" "tcp:${REBORN_BRIDGE_PORT}" >/dev/null
fi
echo "Reborn bridge managed session on ${REBORN_BRIDGE_BIND}:${REBORN_BRIDGE_PORT}."
exec python3 "$(dirname "$0")/reborn_bridge.py"
