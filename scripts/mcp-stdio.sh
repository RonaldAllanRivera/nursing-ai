#!/usr/bin/env bash
# Starts the MCP server on standard input and output, against the local Compose database.
# An AI client starts this over SSH or directly. Standard output carries protocol messages and
# nothing else, so this script prints nothing of its own; its errors go to standard error.
set -euo pipefail

fail() {
  echo "mcp-stdio: $*" >&2
  exit 1
}

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
project="nursing-ai-${PORT_OFFSET:-0}"

address="$(docker compose -p "$project" port db 5432)" ||
  fail "could not ask Docker for the database of $project; is it running?"
address="${address%%$'\n'*}"
[[ "$address" == *:* ]] || fail "Docker gave no database address for $project"
host="${address%:*}"
port="${address##*:}"
# A database published on every interface is still reached through this computer's own address.
case "$host" in
  *[!0.:\[\]]*) ;;
  *) host="127.0.0.1" ;;
esac

# Only the password line of .env is read, and never printed.
password="${POSTGRES_PASSWORD:-}"
if [[ -z "$password" && -f "$root/.env" ]]; then
  password="$(grep -m1 '^POSTGRES_PASSWORD=' "$root/.env" | cut -d= -f2- || true)"
  password="${password%\"}"
  password="${password#\"}"
fi
password="${password:-localdev}"

if command -v uv >/dev/null 2>&1; then
  uv_bin="$(command -v uv)"
elif [[ -x "$HOME/.local/bin/uv" ]]; then
  uv_bin="$HOME/.local/bin/uv"
else
  fail "uv was not found on PATH or in \$HOME/.local/bin"
fi

export DATABASE_URL="postgresql+asyncpg://app:${password}@${host}:${port}/app"
unset VIRTUAL_ENV
cd "$root"
exec "$uv_bin" run --quiet --frozen --package nursing-mcp python -m nursing_mcp stdio
