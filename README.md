[English](README.md) | [简体中文](README.zh-CN.md)

# AGY Codex Bridge

**AGY Codex Bridge** packages an asynchronous [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) bridge and an **Antigravity Plugin** (`agy-codex-bridge`) so **Gemini (Antigravity)** and **OpenAI Codex CLI** can collaborate cleanly across coding, testing, experiment execution, and data analysis tasks.

## Architecture

```text
+-------------------------------------------------------------------+
| Antigravity (Gemini)                                              |
|  - Plugin: agy-codex-bridge                                       |
|    * rules/AGENTS.md        (Role split & collaboration policy)   |
|    * skills/codex-collab    (Plan Gate -> Monitor -> Review loop) |
|    * mcp_config.json        (Streamable HTTP or stdio transport)  |
+---------------------------------+---------------------------------+
                                  | MCP (codex-bridge)
                                  v
+-------------------------------------------------------------------+
| codex-mcp-bridge (server/server.py)                               |
|  - Detached job runner (job_runner.py) -> `codex exec --json`     |
|  - SQLite WAL store + per-directory write lock + Git diff helper  |
+-------------------------------------------------------------------+
```

- **Gemini (Antigravity)**: architecture planning, task decomposition, execution plan approval gate, code/diff review, and experiment result interpretation.
- **Codex CLI**: source code implementation, running tests/scripts/experiments, and numerical/data analysis.
- **Detached Execution**: jobs run via `start_new_session=True`, surviving MCP client disconnects or long training runs, with structured JSON reports (`report_schema.json`) and Git baseline diffing.

## MCP Tools Reference

| Tool | Description |
| :--- | :--- |
| `codex_submit` | Submit a task (`write` or `readonly`) to Codex CLI; waits up to `wait_seconds` (max 300s) before returning `status="running"` with `job_id`. |
| `codex_resume` | Resume an existing Codex session (`job_id` or `session_id`) for iterative fixes or follow-up analysis. |
| `codex_status` | Check a specific job's status/report or list recent jobs. |
| `codex_logs` | Read condensed event `summary`, raw JSONL `events`, `stderr`, or final `report`. |
| `codex_cancel` | Terminate a running Codex job process group and release its directory write lock. |
| `workspace_diff` | Inspect Git status and diff relative to the job's baseline commit/dirty state or `HEAD`. |

## Prerequisites

- **Antigravity** IDE / CLI
- **Codex CLI** installed and authenticated (`codex --version` works in your shell)
- **Python >= 3.11** (plus [`uv`](https://docs.astral.sh/uv/) recommended, or standard `python3 -m venv` + `pip`)
- **Git** (optional, enables baseline diff tracking via `workspace_diff`)

## Quick Start

Clone the repository and run `./install.sh`:

```bash
git clone https://github.com/sorui-qin/agy-codex-bridge.git
cd agy-codex-bridge
```

### 1. Default: Streamable HTTP + Antigravity Plugin (Recommended on Linux / Remote-SSH)

```bash
./install.sh
```

This installs:
- Server files to `~/.local/share/codex-mcp-bridge` with a Python `.venv`
- Optional env config template at `~/.config/codex-mcp-bridge/env` (existing file is preserved)
- Antigravity Plugin at `~/.gemini/config/plugins/agy-codex-bridge/`
- `systemd --user` service `codex-mcp-bridge.service` listening on `http://127.0.0.1:8765/mcp` (if `systemd --user` is unavailable, prints the manual start command)

### 2. Plug-and-Play `stdio` Mode (No Background Daemon)

Ideal for macOS, containers, WSL without systemd, or single-machine zero-daemon setups:

```bash
./install.sh --mode stdio
```

Antigravity spawns `server.py --transport stdio` on demand, while long-running Codex jobs still detach independently via `job_runner.py`.

### 3. Loose Config Mode (`--loose`)

If you prefer standalone `~/.gemini/config/skills/codex-collab` and `~/.gemini/config/mcp_config.json` entries instead of a Plugin bundle:

```bash
./install.sh --loose
```

### Installer Options

```text
./install.sh [OPTIONS]
  --mode <http|stdio>   MCP transport mode (default: http)
  --loose               Install loose files into ~/.gemini/config/ instead of Plugin bundle
  --host <HOST>         HTTP bind host (default: 127.0.0.1)
  --port <PORT>         HTTP bind port (default: 8765)
  --proxy <URL>         Optional CODEX_PROXY_URL to store in ~/.config/codex-mcp-bridge/env
  --codex-bin <PATH>    Explicit Codex CLI binary path to store in env file
  --install-dir <DIR>   Server installation directory (default: ~/.local/share/codex-mcp-bridge)
  --no-systemd          Skip systemd --user service setup in http mode
```

## Remote-SSH Usage

- **Remote AGY workspace (Remote-SSH)**: run `./install.sh` on the remote host. Antigravity connects to `http://127.0.0.1:8765/mcp` on the remote host (or spawns `stdio` there).
- **Local AGY talking to a remote Codex host**: run the HTTP server on the remote machine (`./install.sh --mode http`) and forward port `8765` over SSH:
  ```bash
  ssh -N -L 8765:127.0.0.1:8765 user@remote-host
  ```
  Then point your local Antigravity `mcp_config.json` at `http://127.0.0.1:8765/mcp`.

## Configuration (`~/.config/codex-mcp-bridge/env`)

Both HTTP (`systemd` `EnvironmentFile`) and `stdio` modes automatically load `~/.config/codex-mcp-bridge/env` (process environment variables always take precedence):

```bash
# Path to the Codex CLI binary (resolved from PATH if omitted)
# CODEX_BIN=/path/to/codex

# Optional HTTP proxy for Codex CLI (disabled by default; auto-probed before use)
# CODEX_PROXY_URL=http://127.0.0.1:7890

# Optional custom state directory for jobs.db and per-job artifacts
# CODEX_BRIDGE_STATE_DIR=~/.local/state/codex-mcp-bridge
```

When `CODEX_PROXY_URL` is set, `job_runner.py` probes the local proxy port first: if reachable, it injects `HTTP_PROXY`/`HTTPS_PROXY` for Codex CLI while keeping `NO_PROXY=localhost,127.0.0.1,::1`; if unreachable, it strips proxy variables so jobs do not hang.

## Managing the Plugin & Troubleshooting

- Toggle the plugin on or off as one unit in Antigravity's **Customizations** page (**AGY Codex Bridge**).
- Check HTTP daemon status & logs:
  ```bash
  systemctl --user status codex-mcp-bridge.service
  journalctl --user -u codex-mcp-bridge.service -n 50 --no-pager
  ```
- Inspect job artifacts (`events.jsonl`, `stderr.log`, `runner.log`, `last_message.json`) under `~/.local/state/codex-mcp-bridge/jobs/<job_id>/`.

## Uninstall

```bash
./uninstall.sh          # Remove service, plugin, and server dir (keeps job history & env)
./uninstall.sh --purge  # Also remove ~/.local/state/codex-mcp-bridge and ~/.config/codex-mcp-bridge
```

## License

[MIT](LICENSE)
