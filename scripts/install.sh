#!/usr/bin/env bash
# Install, upgrade, rollback, or uninstall PRKit into an isolated per-user venv.
# Installs exclusively from a local verified wheel.
set -euo pipefail

VENV_DIR="${PRKIT_VENV:-$HOME/.local/share/prkit/venv}"

if [[ "${1:-}" == "--uninstall" ]]; then
  if [[ -d "$VENV_DIR" ]]; then
    rm -rf "$VENV_DIR"
    echo "Removed isolated PRKit venv: $VENV_DIR"
  else
    echo "PRKit venv not found at $VENV_DIR"
  fi
  echo "Per-user state under ${PRKIT_HOME:-$HOME/.local/share/prkit} was preserved."
  exit 0
fi

WHEEL="${1:-}"
if [[ -z "$WHEEL" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  WHEEL="$(ls "$SCRIPT_DIR"/../dist/prkit-*.whl 2>/dev/null | head -n 1 || true)"
fi
if [[ -z "$WHEEL" || ! -f "$WHEEL" ]]; then
  echo "Usage: $0 <path-to-prkit.whl> | --uninstall" >&2
  exit 1
fi

if [[ ! -d "$VENV_DIR" ]]; then
  python3 -m venv "$VENV_DIR"
fi

"$VENV_DIR/bin/pip" install --upgrade --force-reinstall --no-deps "$WHEEL"
"$VENV_DIR/bin/prkit" --version
echo "Installed PRKit at $VENV_DIR/bin/prkit"
