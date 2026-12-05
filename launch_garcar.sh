#!/usr/bin/env bash
# Start the Garcar customer-to-cash portal on loopback by default.
set -euo pipefail
: "${GARCAR_PORTAL_DB:=$HOME/.garcar/orders.sqlite3}"
: "${GARCAR_HOST:=127.0.0.1}"
: "${PORT:=8091}"
if [[ -z "${GARCAR_OPERATOR_TOKEN:-}" ]]; then
  echo "Refusing to start: set a strong GARCAR_OPERATOR_TOKEN in your private environment." >&2
  echo "Generate one with: python3 -c 'import secrets; print(secrets.token_urlsafe(36))'" >&2
  exit 1
fi
export GARCAR_PORTAL_DB GARCAR_HOST PORT
exec python3 -m portal.server
