#!/bin/sh
# Delegate recording to its standalone checkout; never use this project's Python.
set -eu

if [ -z "${HOME:-}" ]; then
  printf '%s\n' 'Record Flow: HOME must be set to locate ~/Git/record-flow.' >&2
  exit 1
fi

ROOT="$HOME/Git/record-flow"
PYTHON="$ROOT/.venv/bin/python"
CLI="$ROOT/src/record_flow.py"

if [ ! -d "$ROOT" ]; then
  printf 'Record Flow: checkout not found at %s. Set up ~/Git/record-flow first.\n' "$ROOT" >&2
  exit 1
fi
if [ ! -x "$PYTHON" ]; then
  printf 'Record Flow: executable interpreter missing at %s. Follow the Install section in %s/README.md to create its virtual environment and install dependencies.\n' "$PYTHON" "$ROOT" >&2
  exit 1
fi
if [ ! -f "$CLI" ] || [ ! -r "$CLI" ]; then
  printf 'Record Flow: CLI missing or unreadable at %s. Restore the standalone checkout; no local fallback is available.\n' "$CLI" >&2
  exit 1
fi

cd "$ROOT"
# Safe CLI probes should not write bytecode into the standalone checkout.
exec "$PYTHON" -B "$CLI" "$@"
