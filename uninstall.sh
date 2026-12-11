#!/usr/bin/env bash
set -euo pipefail

PURGE=0
INSTALL_DIR="${HOME}/.local/share/codex-mcp-bridge"

usage() {
  cat <<'EOF'
Uninstall agy-codex-bridge MCP server and Antigravity plugin.

Usage:
  ./uninstall.sh [OPTIONS]

Options:
  --purge               Also remove ~/.local/state/codex-mcp-bridge and ~/.config/codex-mcp-bridge
  --install-dir <DIR>   Server installation directory (default: ~/.local/share/codex-mcp-bridge)
  -h, --help            Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --purge)
      PURGE=1
      shift
      ;;
    --install-dir)
      [[ $# -ge 2 ]] || { echo "Error: --install-dir requires an argument" >&2; exit 2; }
      INSTALL_DIR="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

SERVICE_FILE="${HOME}/.config/systemd/user/codex-mcp-bridge.service"
if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
  systemctl --user stop codex-mcp-bridge.service 2>/dev/null || true
  systemctl --user disable codex-mcp-bridge.service 2>/dev/null || true
fi
if [[ -f "$SERVICE_FILE" ]]; then
  rm -f "$SERVICE_FILE"
  if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
    systemctl --user daemon-reload 2>/dev/null || true
  fi
fi

PLUGIN_DIR="${HOME}/.gemini/config/plugins/agy-codex-bridge"
if [[ -d "$PLUGIN_DIR" ]]; then
  rm -rf "$PLUGIN_DIR"
  echo "Removed plugin: ${PLUGIN_DIR}"
fi

if [[ -d "$INSTALL_DIR" ]]; then
  rm -rf "$INSTALL_DIR"
  echo "Removed server directory: ${INSTALL_DIR}"
fi

if [[ "$PURGE" -eq 1 ]]; then
  rm -rf "${HOME}/.local/state/codex-mcp-bridge" "${HOME}/.config/codex-mcp-bridge"
  echo "Purged state and config directories."
else
  echo "Kept ~/.local/state/codex-mcp-bridge and ~/.config/codex-mcp-bridge (pass --purge to remove)."
fi

echo "Uninstall complete."
