[English](README.md) | [简体中文](README.zh-CN.md)

# AGY Codex Bridge

**AGY Codex Bridge** 将异步 [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) 桥接服务与 **Antigravity 原生插件**（`agy-codex-bridge`）打包在一起，用于实现 **Gemini（Antigravity）** 与 **OpenAI Codex CLI** 在编码、测试、实验运行和数据分析任务上的高效协同。

## 架构概览

```text
+-------------------------------------------------------------------+
| Antigravity (Gemini)                                              |
|  - 插件: agy-codex-bridge                                         |
|    * rules/AGENTS.md        (角色分工与全局协作策略)              |
|    * skills/codex-collab    (计划审批 -> 监控 -> 审查修复闭环)    |
|    * mcp_config.json        (支持 Streamable HTTP 或 stdio)       |
+---------------------------------+---------------------------------+
                                  | MCP (codex-bridge)
                                  v
+-------------------------------------------------------------------+
| codex-mcp-bridge (server/server.py)                               |
|  - 独立会话执行器 (job_runner.py) -> `codex exec --json`          |
|  - SQLite WAL 状态库 + 同目录写锁 + Git baseline/diff 审查工具    |
+-------------------------------------------------------------------+
```

- **Gemini（Antigravity）**：负责架构规划、任务拆解、执行计划审批门禁、代码/Diff 审查以及实验结果解读。
- **Codex CLI**：负责源码编写、测试与实验脚本执行、数值/数据分析。
- **脱离会话后台运行**：任务通过 `start_new_session=True` 独立运行，长跑训练或客户端重连不会中断任务；结束后输出结构化 JSON 报告（`report_schema.json`）并自动统计工作区 Git 变更。

## MCP 工具列表

| 工具名 | 功能说明 |
| :--- | :--- |
| `codex_submit` | 向 Codex CLI 提交任务（`write` 或 `readonly`）；最多同步等待 `wait_seconds`（上限 300s），超时则返回 `status="running"` 与 `job_id`。 |
| `codex_resume` | 基于已有 `job_id` 或 `session_id` 恢复 Codex 会话，用于多轮自动修复或追问分析。 |
| `codex_status` | 查询指定 `job_id` 状态与报告，或列出最近任务。 |
| `codex_logs` | 查看精简事件流 `summary`、原始 JSONL `events`、`stderr` 或最终 `report`。 |
| `codex_cancel` | 终止运行中的 Codex 进程组并释放目录写锁。 |
| `workspace_diff` | 对比任务启动前的 Git baseline（或 `HEAD`）输出修改文件清单与 diff。 |

## 环境要求

- **Antigravity** IDE / CLI
- 已安装并完成登录认证的 **Codex CLI**（终端可执行 `codex --version`）
- **Python >= 3.11**（推荐配合 [`uv`](https://docs.astral.sh/uv/)，也兼容标准 `python3 -m venv` + `pip`）
- **Git**（可选，用于 `workspace_diff` 基线变更对比）

## 快速开始

```bash
git clone https://github.com/sorui-qin/agy-codex-bridge.git
cd agy-codex-bridge
```

### 1. 默认模式：Streamable HTTP + Antigravity Plugin（推荐用于 Linux / Remote-SSH）

```bash
./install.sh
```

脚本会自动完成：
- 将服务端安装至 `~/.local/share/codex-mcp-bridge` 并配置 `.venv`
- 在 `~/.config/codex-mcp-bridge/env` 生成可选环境配置文件（若已存在则保留不覆盖）
- 安装 Antigravity 插件到 `~/.gemini/config/plugins/agy-codex-bridge/`
- 配置并启动 `systemd --user` 服务 `codex-mcp-bridge.service`，监听 `http://127.0.0.1:8765/mcp`（若当前系统无 systemd，会打印手动启动命令）

### 2. 免常驻服务 `stdio` 模式（跨平台即插即用）

适合 macOS、容器、无 systemd 的 WSL 或希望零后台进程管理的场景：

```bash
./install.sh --mode stdio
```

该模式下由 Antigravity 按需拉起 `server.py --transport stdio`，但异步长任务仍会由 `job_runner.py` 独立脱离运行。

### 3. 散装配置模式（`--loose`）

如果你希望直接部署到 `~/.gemini/config/skills/codex-collab` 和 `~/.gemini/config/mcp_config.json` 而不是 Plugin 包：

```bash
./install.sh --loose
```

### 安装脚本参数说明

```text
./install.sh [OPTIONS]
  --mode <http|stdio>   MCP 传输模式（默认：http）
  --loose               使用散装配置方式写入 ~/.gemini/config/，不安装 Plugin
  --host <HOST>         HTTP 监听地址（默认：127.0.0.1）
  --port <PORT>         HTTP 监听端口（默认：8765）
  --proxy <URL>         可选：写入 CODEX_PROXY_URL 到 ~/.config/codex-mcp-bridge/env
  --codex-bin <PATH>    可选：显式指定 codex 可执行文件路径
  --install-dir <DIR>   服务端安装目录（默认：~/.local/share/codex-mcp-bridge）
  --no-systemd          http 模式下跳过 systemd --user 服务配置
```

## Remote-SSH 远程开发用法

- **在远程机器打开 Antigravity Remote-SSH 工作区**：直接在远程机器运行 `./install.sh` 即可。
- **本地 Antigravity 连接远程机器上的 Codex**：在远程机器启动 HTTP 服务（`./install.sh --mode http`），然后本地通过 SSH 端口转发：
  ```bash
  ssh -N -L 8765:127.0.0.1:8765 user@remote-host
  ```
  本地 Antigravity 配置保持指向 `http://127.0.0.1:8765/mcp` 即可。

## 环境配置（`~/.config/codex-mcp-bridge/env`）

HTTP 模式（`systemd` `EnvironmentFile`）和 `stdio` 模式都会自动读取 `~/.config/codex-mcp-bridge/env`（进程已显式设置的环境变量优先级更高）：

```bash
# Codex CLI 路径（不填则自动从 PATH 查找）
# CODEX_BIN=/path/to/codex

# 可选：为 Codex CLI 配置本地代理（默认不启用；启用前会自动探测端口是否可达）
# CODEX_PROXY_URL=http://127.0.0.1:7890

# 可选：自定义 SQLite 任务数据库与日志存放目录
# CODEX_BRIDGE_STATE_DIR=~/.local/state/codex-mcp-bridge
```

当配置了 `CODEX_PROXY_URL` 时，`job_runner.py` 会先探测代理端口：端口连通才注入 `HTTP_PROXY`/`HTTPS_PROXY`（同时保留 `NO_PROXY=localhost,127.0.0.1,::1`），端口未开启时则自动清理代理变量避免请求卡死。

## 插件管理与排查

- 可在 Antigravity 的 **Customizations** 页面中一键启用/禁用 **AGY Codex Bridge**（包含 MCP、Skill 与协作 Rule）。
- 查看 HTTP 服务状态与日志：
  ```bash
  systemctl --user status codex-mcp-bridge.service
  journalctl --user -u codex-mcp-bridge.service -n 50 --no-pager
  ```
- 查看单次任务的详细日志与报告：`~/.local/state/codex-mcp-bridge/jobs/<job_id>/`。

## 卸载

```bash
./uninstall.sh          # 移除服务、插件和服务端目录（保留任务历史与 env 配置）
./uninstall.sh --purge  # 同时清理 ~/.local/state/codex-mcp-bridge 与 ~/.config/codex-mcp-bridge
```

## 开源协议

[MIT](LICENSE)
