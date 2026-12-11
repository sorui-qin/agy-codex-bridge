"""Detached job runner executing Codex CLI in non-interactive JSONL mode."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from store import get_job, job_dir, load_env_file, update_job

SCHEMA_PATH = Path(__file__).resolve().parent / "report_schema.json"


def resolve_codex_bin(env: dict[str, str] | None = None) -> str:
    """Resolve the Codex CLI executable from CODEX_BIN or PATH."""
    source = env if env is not None else os.environ
    configured = source.get("CODEX_BIN", "").strip()
    if configured:
        return os.path.expanduser(configured)
    found = shutil.which("codex", path=source.get("PATH"))
    if found:
        return found
    return "codex"


def _probe_proxy(proxy_url: str, timeout: float = 0.2) -> bool:
    """Return True if the configured local HTTP proxy port accepts TCP connections."""
    try:
        host_port = proxy_url.split("://", 1)[-1].split("/", 1)[0]
        host, port_str = host_port.rsplit(":", 1)
        with socket.create_connection((host, int(port_str)), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def _merge_no_proxy(existing: str | None) -> str:
    """Ensure loopback addresses are included in NO_PROXY without dropping existing entries."""
    required = ("localhost", "127.0.0.1", "::1")
    entries = [item.strip() for item in (existing or "").split(",") if item.strip()]
    for host in required:
        if host not in entries:
            entries.append(host)
    return ",".join(entries)


def _build_child_env() -> dict[str, str]:
    """Build environment variables for Codex CLI, optionally toggling a configured proxy."""
    env = os.environ.copy()
    codex_bin = resolve_codex_bin(env)
    if os.path.sep in codex_bin:
        codex_dir = str(Path(codex_bin).parent)
        if Path(codex_dir).is_dir():
            current_path = env.get("PATH", "")
            path_parts = [p for p in current_path.split(":") if p]
            if codex_dir not in path_parts:
                env["PATH"] = f"{codex_dir}:{current_path}" if current_path else codex_dir

    env.setdefault("PYTHONUNBUFFERED", "1")
    merged_no_proxy = _merge_no_proxy(env.get("NO_PROXY") or env.get("no_proxy"))
    env["NO_PROXY"] = merged_no_proxy
    env["no_proxy"] = merged_no_proxy

    proxy_url = env.get("CODEX_PROXY_URL", "").strip()
    if proxy_url:
        if _probe_proxy(proxy_url):
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                env[key] = proxy_url
        else:
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
                env.pop(key, None)
    return env


def _extract_session_id(event: dict[str, Any]) -> str | None:
    """Extract thread/session ID from a Codex JSONL event."""
    for key in ("thread_id", "session_id"):
        val = event.get(key)
        if isinstance(val, str) and val:
            return val
    thread = event.get("thread")
    if isinstance(thread, dict):
        val = thread.get("id")
        if isinstance(val, str) and val:
            return val
    return None


def _build_codex_argv(
    job: dict[str, Any],
    meta: dict[str, Any],
    last_msg_path: Path,
    codex_bin: str | None = None,
) -> list[str]:
    """Construct the exact `codex exec` or `codex exec resume` command line."""
    resolved_bin = codex_bin or resolve_codex_bin()
    action = job["action"]
    cwd = job["cwd"]
    mode = job["mode"]
    sandbox = job.get("sandbox") or "auto_review"
    model = job.get("model")
    add_dirs: list[str] = meta.get("add_dirs") or []
    images: list[str] = meta.get("images") or []
    is_git_repo = bool(meta.get("is_git_repo", True))

    if action == "resume":
        session_id = job.get("session_id")
        if not session_id:
            raise ValueError("Cannot resume job without session_id")
        argv = [
            resolved_bin,
            "exec",
            "resume",
            "--json",
            "--output-schema",
            str(SCHEMA_PATH),
            "-o",
            str(last_msg_path),
        ]
        if sandbox == "danger-full-access":
            argv.append("--dangerously-bypass-approvals-and-sandbox")
        if model:
            argv.extend(["-m", model])
        for img in images:
            argv.extend(["-i", img])
        if not is_git_repo:
            argv.append("--skip-git-repo-check")
        argv.extend([session_id, "-"])
        return argv

    # action == "submit"
    argv = [
        resolved_bin,
        "exec",
        "-C",
        cwd,
        "--json",
        "--output-schema",
        str(SCHEMA_PATH),
        "-o",
        str(last_msg_path),
    ]
    if sandbox == "danger-full-access":
        argv.append("--dangerously-bypass-approvals-and-sandbox")
    elif sandbox == "read-only" or (mode == "readonly" and sandbox == "auto_review"):
        argv.extend(["-s", "read-only"])
    elif sandbox == "workspace-write":
        argv.extend(["-s", "workspace-write"])
    else:
        argv.append("--approve-for-me")

    for extra_dir in add_dirs:
        argv.extend(["--add-dir", extra_dir])
    if model:
        argv.extend(["-m", model])
    for img in images:
        argv.extend(["-i", img])
    if not is_git_repo:
        argv.append("--skip-git-repo-check")
    argv.append("-")
    return argv


def _read_report(last_msg_path: Path) -> str | None:
    """Read and normalize `last_message.json` emitted by Codex."""
    if not last_msg_path.exists():
        return None
    raw = last_msg_path.read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return json.dumps(parsed, ensure_ascii=False)
    except json.JSONDecodeError:
        return json.dumps({"raw_message": raw}, ensure_ascii=False)


def main() -> int:
    load_env_file()

    if len(sys.argv) != 2:
        print("Usage: job_runner.py <job_id>", file=sys.stderr)
        return 2

    job_id = sys.argv[1]
    job = get_job(job_id, reconcile=False)
    if job is None:
        print(f"Job not found: {job_id}", file=sys.stderr)
        return 1

    jdir = job_dir(job_id)
    prompt_path = jdir / "prompt.txt"
    meta_path = jdir / "meta.json"
    events_path = jdir / "events.jsonl"
    stderr_path = jdir / "stderr.log"
    last_msg_path = jdir / "last_message.json"

    prompt_text = prompt_path.read_text(encoding="utf-8")
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}

    pid = os.getpid()
    pgid = os.getpgrp()
    update_job(
        job_id,
        status="running",
        pid=pid,
        pgid=pgid,
        started_at=time.time(),
    )

    env = _build_child_env()
    codex_bin = resolve_codex_bin(env)
    try:
        argv = _build_codex_argv(job, meta, last_msg_path, codex_bin=codex_bin)
    except Exception as exc:
        update_job(
            job_id,
            status="failed",
            error=f"Failed to build Codex command: {exc}",
            finished_at=time.time(),
        )
        return 1

    canceled_flag = False
    proc: subprocess.Popen[str] | None = None

    def _handle_sigterm(signum: int, _frame: Any) -> None:
        nonlocal canceled_flag
        canceled_flag = True
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass

    signal.signal(signal.SIGTERM, _handle_sigterm)

    try:
        proc = subprocess.Popen(
            argv,
            cwd=job["cwd"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            start_new_session=True,
        )
    except Exception as exc:
        update_job(
            job_id,
            status="failed",
            error=f"Failed to launch Codex CLI: {exc}",
            finished_at=time.time(),
        )
        return 1

    if proc.stdin is not None:
        try:
            proc.stdin.write(prompt_text)
            proc.stdin.close()
        except BrokenPipeError:
            pass

    def _pump_stderr() -> None:
        if proc.stderr is None:
            return
        with stderr_path.open("a", encoding="utf-8") as ferr:
            for line in proc.stderr:
                ferr.write(line)
                ferr.flush()

    stderr_thread = threading.Thread(target=_pump_stderr, daemon=True)
    stderr_thread.start()

    session_id_recorded = bool(job.get("session_id"))
    with events_path.open("a", encoding="utf-8") as fev:
        if proc.stdout is not None:
            for line in proc.stdout:
                fev.write(line)
                fev.flush()
                if not session_id_recorded:
                    try:
                        ev = json.loads(line)
                        if isinstance(ev, dict):
                            sid = _extract_session_id(ev)
                            if sid:
                                update_job(job_id, session_id=sid)
                                session_id_recorded = True
                    except json.JSONDecodeError:
                        pass

    exit_code = proc.wait()
    stderr_thread.join(timeout=2.0)

    report_json = _read_report(last_msg_path)
    latest = get_job(job_id, reconcile=False)
    already_canceled = latest is not None and latest.get("status") == "canceled"

    if canceled_flag or already_canceled:
        final_status = "canceled"
        error_msg = (latest or {}).get("error") or "Canceled by user"
    elif exit_code == 0:
        final_status = "succeeded"
        error_msg = None
    else:
        final_status = "failed"
        stderr_tail = ""
        if stderr_path.exists():
            stderr_lines = stderr_path.read_text(encoding="utf-8", errors="replace").splitlines()
            stderr_tail = "\n".join(stderr_lines[-10:])
        error_msg = f"codex exited with code {exit_code}" + (f": {stderr_tail}" if stderr_tail else "")

    update_job(
        job_id,
        status=final_status,
        exit_code=exit_code,
        report_json=report_json,
        error=error_msg,
        finished_at=time.time(),
    )
    return 0 if final_status == "succeeded" else 1


if __name__ == "__main__":
    raise SystemExit(main())
