#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

MODE="http"
LOOSE=0
HOST="127.0.0.1"
PORT="8765"
PROXY_URL=""
CODEX_BIN_ARG=""
INSTALL_DIR="${HOME}/.local/share/codex-mcp-bridge"
NO_SYSTEMD=0

usage() {
  cat <<'EOF'
Install agy-codex-bridge MCP server and Antigravity plugin/configuration.

Usage:
  ./install.sh [OPTIONS]

Options:
  --mode <http|stdio>   MCP transport mode (default: http)
  --loose               Install loose files into ~/.gemini/config/ instead of Plugin bundle
  --host <HOST>         HTTP bind host (default: 127.0.0.1)
  --port <PORT>         HTTP bind port (default: 8765)
  --proxy <URL>         Optional CODEX_PROXY_URL to store in ~/.config/codex-mcp-bridge/env
  --codex-bin <PATH>    Explicit Codex CLI binary path to store in env file
  --install-dir <DIR>   Server installation directory (default: ~/.local/share/codex-mcp-bridge)
  --no-systemd          Skip systemd --user service setup in http mode
  -h, --help            Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode)
      [[ $# -ge 2 ]] || { echo "Error: --mode requires an argument" >&2; exit 2; }
      MODE="$2"
      shift 2
      ;;
    --loose)
      LOOSE=1
      shift
      ;;
    --host)
      [[ $# -ge 2 ]] || { echo "Error: --host requires an argument" >&2; exit 2; }
      HOST="$2"
      shift 2
      ;;
    --port)
      [[ $# -ge 2 ]] || { echo "Error: --port requires an argument" >&2; exit 2; }
      PORT="$2"
      shift 2
      ;;
    --proxy)
      [[ $# -ge 2 ]] || { echo "Error: --proxy requires an argument" >&2; exit 2; }
      PROXY_URL="$2"
      shift 2
      ;;
    --codex-bin)
      [[ $# -ge 2 ]] || { echo "Error: --codex-bin requires an argument" >&2; exit 2; }
      CODEX_BIN_ARG="$2"
      shift 2
      ;;
    --install-dir)
      [[ $# -ge 2 ]] || { echo "Error: --install-dir requires an argument" >&2; exit 2; }
      INSTALL_DIR="$2"
      shift 2
      ;;
    --no-systemd)
      NO_SYSTEMD=1
      shift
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

if [[ "$MODE" != "http" && "$MODE" != "stdio" ]]; then
  echo "Error: --mode must be 'http' or 'stdio' (got '$MODE')" >&2
  exit 2
fi

if ! [[ "$PORT" =~ ^[0-9]+$ ]] || (( PORT < 1 || PORT > 65535 )); then
  echo "Error: --port must be an integer between 1 and 65535 (got '$PORT')" >&2
  exit 2
fi

PYTHON_SYS="$(command -v python3 || true)"
if [[ -z "$PYTHON_SYS" ]]; then
  echo "Error: python3 is required (>=3.11)" >&2
  exit 1
fi

echo "[1/5] Installing MCP server files to ${INSTALL_DIR}..."
mkdir -p "$INSTALL_DIR"
for fname in pyproject.toml uv.lock report_schema.json store.py job_runner.py server.py; do
  cp "${SCRIPT_DIR}/server/${fname}" "${INSTALL_DIR}/${fname}"
done

echo "[2/5] Setting up Python virtual environment..."
VENV_PYTHON="${INSTALL_DIR}/.venv/bin/python"
if command -v uv >/dev/null 2>&1; then
  if ! (cd "$INSTALL_DIR" && (uv sync --frozen --offline 2>/dev/null || uv sync --frozen || uv sync)); then
    if [[ -x "$VENV_PYTHON" ]] && "$VENV_PYTHON" -c "import mcp" >/dev/null 2>&1; then
      echo "Warning: uv sync failed, reusing existing working .venv at ${INSTALL_DIR}/.venv" >&2
    else
      echo "Error: uv sync failed and no working .venv with mcp exists." >&2
      exit 1
    fi
  fi
else
  if [[ ! -x "$VENV_PYTHON" ]]; then
    "$PYTHON_SYS" -m venv "${INSTALL_DIR}/.venv"
  fi
  if ! "${INSTALL_DIR}/.venv/bin/pip" install -e "$INSTALL_DIR"; then
    if "$VENV_PYTHON" -c "import mcp" >/dev/null 2>&1; then
      echo "Warning: pip install failed, reusing existing working .venv at ${INSTALL_DIR}/.venv" >&2
    else
      echo "Error: pip install failed and no working .venv with mcp exists." >&2
      exit 1
    fi
  fi
fi

echo "[3/5] Preparing environment config..."
ENV_DIR="${HOME}/.config/codex-mcp-bridge"
ENV_FILE="${ENV_DIR}/env"
mkdir -p "$ENV_DIR"
NEW_ENV=0
if [[ ! -f "$ENV_FILE" ]]; then
  cp "${SCRIPT_DIR}/templates/env.example" "$ENV_FILE"
  NEW_ENV=1
fi

DETECTED_CODEX=""
if [[ -n "$CODEX_BIN_ARG" ]]; then
  DETECTED_CODEX="$CODEX_BIN_ARG"
elif [[ "$NEW_ENV" -eq 1 ]]; then
  FOUND_CODEX="$(command -v codex || true)"
  if [[ -n "$FOUND_CODEX" ]]; then
    case "$FOUND_CODEX" in
      /usr/local/bin/codex|/usr/bin/codex|/bin/codex) ;;
      *) DETECTED_CODEX="$FOUND_CODEX" ;;
    esac
  fi
fi

if [[ -n "$DETECTED_CODEX" || -n "$PROXY_URL" ]]; then
  "$VENV_PYTHON" - "$ENV_FILE" "$DETECTED_CODEX" "$PROXY_URL" <<'PY'
import sys
from pathlib import Path

env_path = Path(sys.argv[1])
codex_bin = sys.argv[2]
proxy_url = sys.argv[3]

lines = env_path.read_text(encoding="utf-8").splitlines()

def upsert(lines: list[str], key: str, value: str) -> list[str]:
    if not value:
        return lines
    out: list[str] = []
    replaced = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(f"{key}=") or stripped.startswith(f"export {key}="):
            if not replaced:
                out.append(f"{key}={value}")
                replaced = True
            continue
        out.append(line)
    if not replaced:
        out.append(f"{key}={value}")
    return out

lines = upsert(lines, "CODEX_BIN", codex_bin)
lines = upsert(lines, "CODEX_PROXY_URL", proxy_url)
env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
fi

echo "[4/5] Installing Antigravity integration..."
GEMINI_CFG_DIR="${HOME}/.gemini/config"
mkdir -p "$GEMINI_CFG_DIR"

if [[ "$LOOSE" -eq 0 ]]; then
  PLUGIN_DEST="${GEMINI_CFG_DIR}/plugins/agy-codex-bridge"
  rm -rf "$PLUGIN_DEST"
  mkdir -p "${PLUGIN_DEST}/assets" "${PLUGIN_DEST}/rules" "${PLUGIN_DEST}/skills/codex-collab"
  cp "${SCRIPT_DIR}/plugin/plugin.json" "${PLUGIN_DEST}/plugin.json"
  cp "${SCRIPT_DIR}/plugin/README.md" "${PLUGIN_DEST}/README.md"
  cp "${SCRIPT_DIR}/plugin/assets/logo.svg" "${PLUGIN_DEST}/assets/logo.svg"
  cp "${SCRIPT_DIR}/plugin/rules/AGENTS.md" "${PLUGIN_DEST}/rules/AGENTS.md"
  cp "${SCRIPT_DIR}/plugin/skills/codex-collab/SKILL.md" "${PLUGIN_DEST}/skills/codex-collab/SKILL.md"

  "$VENV_PYTHON" - "${PLUGIN_DEST}/mcp_config.json" "$MODE" "$HOST" "$PORT" "$VENV_PYTHON" "${INSTALL_DIR}/server.py" <<'PY'
import json
import sys
from pathlib import Path

out_path = Path(sys.argv[1])
mode, host, port, py_bin, server_py = sys.argv[2:7]

if mode == "stdio":
    cfg = {
        "mcpServers": {
            "codex-bridge": {
                "command": py_bin,
                "args": [server_py, "--transport", "stdio"],
            }
        }
    }
else:
    cfg = {
        "mcpServers": {
            "codex-bridge": {
                "url": f"http://{host}:{port}/mcp",
            }
        }
    }

out_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
PY

  if [[ -d "${GEMINI_CFG_DIR}/skills/codex-collab" ]]; then
    echo "Warning: Loose skill detected at ${GEMINI_CFG_DIR}/skills/codex-collab; remove or back it up to avoid duplicate skill override." >&2
  fi
  if [[ -f "${GEMINI_CFG_DIR}/mcp_config.json" ]] && grep -q '"codex-bridge"' "${GEMINI_CFG_DIR}/mcp_config.json" 2>/dev/null; then
    echo "Warning: Global ${GEMINI_CFG_DIR}/mcp_config.json still defines 'codex-bridge'; remove that entry to avoid duplicate MCP server collision with the plugin." >&2
  fi
else
  mkdir -p "${GEMINI_CFG_DIR}/skills/codex-collab"
  cp "${SCRIPT_DIR}/plugin/skills/codex-collab/SKILL.md" "${GEMINI_CFG_DIR}/skills/codex-collab/SKILL.md"

  "$VENV_PYTHON" - "${GEMINI_CFG_DIR}/mcp_config.json" "$MODE" "$HOST" "$PORT" "$VENV_PYTHON" "${INSTALL_DIR}/server.py" <<'PY'
import json
import sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
mode, host, port, py_bin, server_py = sys.argv[2:7]

if cfg_path.exists():
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        data = {}
else:
    data = {}

if not isinstance(data, dict):
    data = {}
servers = data.setdefault("mcpServers", {})
if not isinstance(servers, dict):
    servers = {}
    data["mcpServers"] = servers

if mode == "stdio":
    servers["codex-bridge"] = {
        "command": py_bin,
        "args": [server_py, "--transport", "stdio"],
    }
else:
    servers["codex-bridge"] = {
        "url": f"http://{host}:{port}/mcp",
    }

cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PY

  echo "Note (--loose): Please append or merge ${SCRIPT_DIR}/plugin/rules/AGENTS.md into ${GEMINI_CFG_DIR}/GEMINI.md manually."
fi

echo "[5/5] Configuring service startup..."
if [[ "$MODE" == "http" && "$NO_SYSTEMD" -eq 0 ]]; then
  if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
    SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"
    mkdir -p "$SYSTEMD_USER_DIR"
    SERVICE_FILE="${SYSTEMD_USER_DIR}/codex-mcp-bridge.service"
    DEFAULT_PATH="${HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin"
    if [[ -n "$DETECTED_CODEX" ]]; then
      DEFAULT_PATH="$(dirname "$DETECTED_CODEX"):${DEFAULT_PATH}"
    elif command -v codex >/dev/null 2>&1; then
      DEFAULT_PATH="$(dirname "$(command -v codex)")":${DEFAULT_PATH}
    fi

    "$VENV_PYTHON" - "${SCRIPT_DIR}/templates/codex-mcp-bridge.service.template" "$SERVICE_FILE" "$INSTALL_DIR" "$VENV_PYTHON" "$HOST" "$PORT" "$DEFAULT_PATH" "$ENV_FILE" <<'PY'
import sys
from pathlib import Path

tpl_path, out_path, install_dir, py_bin, host, port, default_path, env_file = sys.argv[1:9]
text = Path(tpl_path).read_text(encoding="utf-8")
replacements = {
    "__INSTALL_DIR__": install_dir,
    "__PYTHON_BIN__": py_bin,
    "__HOST__": host,
    "__PORT__": port,
    "__DEFAULT_PATH__": default_path,
    "__ENV_FILE__": env_file,
}
for k, v in replacements.items():
    text = text.replace(k, v)
Path(out_path).write_text(text, encoding="utf-8")
PY

    systemctl --user daemon-reload
    systemctl --user enable codex-mcp-bridge.service
    systemctl --user restart codex-mcp-bridge.service

    "$VENV_PYTHON" - "$HOST" "$PORT" <<'PY'
import socket
import sys
import time

host = sys.argv[1]
port = int(sys.argv[2])
deadline = time.monotonic() + 5.0
while time.monotonic() < deadline:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            print(f"MCP HTTP server is listening on http://{host}:{port}/mcp")
            sys.exit(0)
    except OSError:
        time.sleep(0.2)
print(f"Warning: server did not start listening on {host}:{port} within 5s. Check 'systemctl --user status codex-mcp-bridge.service'.", file=sys.stderr)
sys.exit(1)
PY
  else
    echo "systemd --user is not available in this environment."
    echo "Start the Streamable HTTP server manually with:"
    echo "  \"${VENV_PYTHON}\" \"${INSTALL_DIR}/server.py\" --transport streamable-http --host \"${HOST}\" --port \"${PORT}\""
  fi
elif [[ "$MODE" == "http" ]]; then
  echo "Skipped systemd setup (--no-systemd). Start manually with:"
  echo "  \"${VENV_PYTHON}\" \"${INSTALL_DIR}/server.py\" --transport streamable-http --host \"${HOST}\" --port \"${PORT}\""
else
  echo "Configured in stdio mode; Antigravity will spawn the MCP server on demand."
fi

echo ""
echo "Installation complete!"
echo "  Server dir : ${INSTALL_DIR}"
echo "  Env file   : ${ENV_FILE}"
if [[ "$LOOSE" -eq 0 ]]; then
  echo "  Plugin dir : ${GEMINI_CFG_DIR}/plugins/agy-codex-bridge"
else
  echo "  Loose cfg  : ${GEMINI_CFG_DIR}/mcp_config.json & ${GEMINI_CFG_DIR}/skills/codex-collab"
fi
echo "  Mode       : ${MODE}"
