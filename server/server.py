"""Streamable HTTP / stdio MCP server exposing asynchronous Codex CLI orchestration tools."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Literal

import anyio
from mcp.server.mcpserver import MCPServer

from store import (
    ACTIVE_STATUSES,
    acquire_or_check_write_lock,
    capture_git_baseline,
    compute_workspace_diff,
    ensure_state_dirs,
    get_job,
    insert_job,
    is_process_alive,
    job_dir,
    list_jobs,
    load_env_file,
    update_job,
)

load_env_file()

RUNNER_PATH = Path(__file__).resolve().parent / "job_runner.py"
DEFAULT_TRANSPORT = os.environ.get("CODEX_BRIDGE_TRANSPORT", "streamable-http")
HOST = os.environ.get("CODEX_BRIDGE_HOST", "127.0.0.1")
PORT = int(os.environ.get("CODEX_BRIDGE_PORT", "8765"))

mcp = MCPServer("codex-bridge")


def _tail_lines(path: Path, count: int) -> list[str]:
    """Read the last `count` lines from a file without loading huge files whole."""
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8", errors="replace") as f:
        return [line.rstrip("\r\n") for line in deque(f, maxlen=max(1, count))]


def _summarize_events(events_path: Path, max_items: int = 20, max_chars: int = 16000) -> list[str]:
    """Condense raw Codex JSONL events into a compact, readable timeline."""
    if not events_path.exists():
        return []

    lines: list[str] = []
    with events_path.open("r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue

            etype = ev.get("type", "")
            if etype == "thread.started":
                lines.append(f"[thread.started] id={ev.get('thread_id', '')}")
            elif etype in ("turn.started", "turn.completed", "turn.failed"):
                err = ev.get("error")
                suffix = f" error={err}" if err else ""
                lines.append(f"[{etype}]{suffix}")
            elif etype in ("item.started", "item.completed"):
                item = ev.get("item")
                if not isinstance(item, dict):
                    continue
                itype = item.get("type", "")
                if itype == "command_execution":
                    cmd = str(item.get("command", ""))[:200]
                    code = item.get("exit_code")
                    status = item.get("status", "")
                    if etype == "item.started":
                        lines.append(f"[cmd.start] {cmd}")
                    else:
                        lines.append(f"[cmd.done exit={code} status={status}] {cmd}")
                elif itype == "agent_message" and etype == "item.completed":
                    text = str(item.get("text", "")).strip()
                    if text:
                        lines.append(f"[agent_message] {text[:400]}")
                elif itype == "reasoning" and etype == "item.completed":
                    text = str(item.get("text", "")).strip()
                    if text:
                        lines.append(f"[reasoning] {text[:200]}")
                elif itype == "file_change" and etype == "item.completed":
                    changes = item.get("changes") or []
                    lines.append(f"[file_change] {len(changes)} file(s)")

    selected = lines[-max_items:]
    output: list[str] = []
    total = 0
    for entry in reversed(selected):
        if total + len(entry) > max_chars:
            break
        output.append(entry)
        total += len(entry)
    output.reverse()
    return output


def _parse_report(report_json: str | None) -> Any:
    """Parse stored report_json safely."""
    if not report_json:
        return None
    try:
        return json.loads(report_json)
    except json.JSONDecodeError:
        return {"raw": report_json}


async def _launch_and_wait(
    *,
    job_id: str,
    cwd: str,
    mode: str,
    action: str,
    prompt: str,
    wait_seconds: int,
    sandbox: str,
    model: str | None,
    add_dirs: list[str] | None,
    images: list[str] | None,
    parent_job_id: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Persist job metadata, spawn detached job_runner.py, and wait up to wait_seconds."""
    ensure_state_dirs()
    baseline = capture_git_baseline(cwd)
    now = time.time()

    jdir = job_dir(job_id)
    jdir.mkdir(parents=True, exist_ok=True)
    (jdir / "prompt.txt").write_text(prompt, encoding="utf-8")
    (jdir / "meta.json").write_text(
        json.dumps(
            {
                "add_dirs": add_dirs or [],
                "images": images or [],
                "is_git_repo": baseline.get("is_git_repo", True),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    insert_job(
        {
            "job_id": job_id,
            "cwd": cwd,
            "mode": mode,
            "action": action,
            "parent_job_id": parent_job_id,
            "session_id": session_id,
            "status": "queued",
            "pid": None,
            "pgid": None,
            "exit_code": None,
            "sandbox": sandbox,
            "model": model,
            "prompt_preview": prompt[:240],
            "baseline_json": json.dumps(baseline, ensure_ascii=False),
            "report_json": None,
            "error": None,
            "created_at": now,
            "started_at": None,
            "finished_at": None,
            "updated_at": now,
        }
    )

    runner_log = (jdir / "runner.log").open("a", encoding="utf-8")
    try:
        subprocess.Popen(
            [sys.executable, str(RUNNER_PATH), job_id],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=runner_log,
            stderr=runner_log,
            start_new_session=True,
        )
    finally:
        runner_log.close()

    bounded_wait = max(0, min(int(wait_seconds), 300))
    deadline = time.monotonic() + bounded_wait
    job = get_job(job_id, reconcile=True)
    while job is not None and job["status"] in ACTIVE_STATUSES and time.monotonic() < deadline:
        await anyio.sleep(0.5)
        job = get_job(job_id, reconcile=True)

    if job is None:
        return {"error": f"Job {job_id} disappeared unexpectedly."}

    elapsed = round(
        (job.get("finished_at") or time.time()) - (job.get("started_at") or job.get("created_at") or now),
        2,
    )
    events_path = jdir / "events.jsonl"

    if job["status"] in ACTIVE_STATUSES:
        return {
            "job_id": job_id,
            "status": job["status"],
            "session_id": job.get("session_id"),
            "cwd": cwd,
            "elapsed_seconds": elapsed,
            "recent_events": _summarize_events(events_path, max_items=10),
            "message": (
                f"Job is still running in the background after waiting {bounded_wait}s. "
                "Use codex_status or codex_logs to monitor progress."
            ),
        }

    diff_summary = compute_workspace_diff(
        cwd=cwd,
        baseline_json=job.get("baseline_json"),
        max_chars=4000,
    )
    return {
        "job_id": job_id,
        "status": job["status"],
        "session_id": job.get("session_id"),
        "cwd": cwd,
        "exit_code": job.get("exit_code"),
        "elapsed_seconds": elapsed,
        "report": _parse_report(job.get("report_json")),
        "error": job.get("error"),
        "changed_since_baseline": diff_summary.get("changed_since_baseline", []),
        "diff_stat": diff_summary.get("diff_stat", ""),
        "recent_events": _summarize_events(events_path, max_items=10),
    }


@mcp.tool()
async def codex_submit(
    cwd: str,
    prompt: str,
    mode: Literal["write", "readonly"] = "write",
    wait_seconds: int = 60,
    add_dirs: list[str] | None = None,
    sandbox: Literal["auto_review", "workspace-write", "read-only", "danger-full-access"] = "auto_review",
    model: str | None = None,
    images: list[str] | None = None,
) -> dict[str, Any]:
    """Submit a new coding, run, or analysis task to Codex CLI.

    Waits up to `wait_seconds` (max 300s) for synchronous completion; if still running,
    returns `status="running"` and `job_id` while execution continues detached.
    """
    norm_cwd = os.path.realpath(os.path.expanduser(cwd))
    if not os.path.isdir(norm_cwd):
        return {"error": f"Working directory does not exist: {norm_cwd}"}

    if mode == "write":
        blocking_job = acquire_or_check_write_lock(norm_cwd)
        if blocking_job:
            return {
                "error": "write_lock_busy",
                "blocking_job_id": blocking_job,
                "cwd": norm_cwd,
                "message": (
                    f"Another write job ({blocking_job}) is already running in {norm_cwd}. "
                    "Wait for it, cancel it, or submit with mode='readonly'."
                ),
            }

    norm_add_dirs = [os.path.realpath(os.path.expanduser(d)) for d in (add_dirs or [])]
    norm_images = [os.path.realpath(os.path.expanduser(i)) for i in (images or [])]
    job_id = uuid.uuid4().hex[:12]

    return await _launch_and_wait(
        job_id=job_id,
        cwd=norm_cwd,
        mode=mode,
        action="submit",
        prompt=prompt,
        wait_seconds=wait_seconds,
        sandbox=sandbox,
        model=model,
        add_dirs=norm_add_dirs,
        images=norm_images,
    )


@mcp.tool()
async def codex_resume(
    prompt: str,
    job_id: str | None = None,
    session_id: str | None = None,
    cwd: str | None = None,
    wait_seconds: int = 60,
    model: str | None = None,
    images: list[str] | None = None,
) -> dict[str, Any]:
    """Resume an existing Codex session for iterative fixes or follow-up analysis."""
    parent_job = get_job(job_id, reconcile=True) if job_id else None
    if job_id and parent_job is None:
        return {"error": f"Parent job_id not found: {job_id}"}

    resolved_session = session_id or (parent_job.get("session_id") if parent_job else None)
    if not resolved_session:
        return {
            "error": "missing_session_id",
            "message": "Could not determine Codex session_id from job_id or arguments.",
        }

    raw_cwd = cwd or (parent_job.get("cwd") if parent_job else None)
    if not raw_cwd:
        return {"error": "cwd is required when parent job_id is not provided."}
    norm_cwd = os.path.realpath(os.path.expanduser(raw_cwd))
    if not os.path.isdir(norm_cwd):
        return {"error": f"Working directory does not exist: {norm_cwd}"}

    mode = (parent_job.get("mode") if parent_job else None) or "write"
    sandbox = (parent_job.get("sandbox") if parent_job else None) or "auto_review"

    if mode == "write":
        blocking_job = acquire_or_check_write_lock(norm_cwd)
        if blocking_job:
            return {
                "error": "write_lock_busy",
                "blocking_job_id": blocking_job,
                "cwd": norm_cwd,
                "message": f"Another write job ({blocking_job}) is already running in {norm_cwd}.",
            }

    new_job_id = uuid.uuid4().hex[:12]
    norm_images = [os.path.realpath(os.path.expanduser(i)) for i in (images or [])]
    return await _launch_and_wait(
        job_id=new_job_id,
        cwd=norm_cwd,
        mode=mode,
        action="resume",
        prompt=prompt,
        wait_seconds=wait_seconds,
        sandbox=sandbox,
        model=model,
        add_dirs=None,
        images=norm_images,
        parent_job_id=job_id,
        session_id=resolved_session,
    )


@mcp.tool()
def codex_status(job_id: str | None = None, limit: int = 10) -> dict[str, Any]:
    """Query status of a specific Codex job or list recent jobs."""
    if not job_id:
        jobs = list_jobs(limit=max(1, min(int(limit), 50)), reconcile=True)
        return {
            "jobs": [
                {
                    "job_id": j["job_id"],
                    "status": j["status"],
                    "action": j["action"],
                    "mode": j["mode"],
                    "cwd": j["cwd"],
                    "session_id": j.get("session_id"),
                    "exit_code": j.get("exit_code"),
                    "prompt_preview": j.get("prompt_preview"),
                    "created_at": j.get("created_at"),
                    "finished_at": j.get("finished_at"),
                }
                for j in jobs
            ]
        }

    job = get_job(job_id, reconcile=True)
    if job is None:
        return {"error": f"Job not found: {job_id}"}

    jdir = job_dir(job_id)
    now = time.time()
    start_ts = job.get("started_at") or job.get("created_at") or now
    elapsed = round((job.get("finished_at") or now) - start_ts, 2)

    result: dict[str, Any] = {
        "job_id": job["job_id"],
        "status": job["status"],
        "action": job["action"],
        "mode": job["mode"],
        "cwd": job["cwd"],
        "session_id": job.get("session_id"),
        "parent_job_id": job.get("parent_job_id"),
        "exit_code": job.get("exit_code"),
        "elapsed_seconds": elapsed,
        "error": job.get("error"),
        "recent_events": _summarize_events(jdir / "events.jsonl", max_items=5),
    }
    if job["status"] not in ACTIVE_STATUSES:
        result["report"] = _parse_report(job.get("report_json"))
        result["report_path"] = str(jdir / "last_message.json")
    return result


@mcp.tool()
def codex_logs(
    job_id: str,
    stream: Literal["summary", "events", "stderr", "report"] = "summary",
    tail_lines: int = 80,
) -> dict[str, Any]:
    """Read condensed events, raw JSONL tail, stderr, or final report for a job."""
    job = get_job(job_id, reconcile=True)
    if job is None:
        return {"error": f"Job not found: {job_id}"}

    jdir = job_dir(job_id)
    capped_lines = max(1, min(int(tail_lines), 300))

    if stream == "summary":
        return {
            "job_id": job_id,
            "status": job["status"],
            "lines": _summarize_events(jdir / "events.jsonl", max_items=capped_lines),
        }
    if stream == "events":
        return {
            "job_id": job_id,
            "status": job["status"],
            "lines": _tail_lines(jdir / "events.jsonl", capped_lines),
        }
    if stream == "stderr":
        return {
            "job_id": job_id,
            "status": job["status"],
            "stderr_lines": _tail_lines(jdir / "stderr.log", capped_lines),
            "runner_log_lines": _tail_lines(jdir / "runner.log", 40),
        }
    return {
        "job_id": job_id,
        "status": job["status"],
        "report": _parse_report(job.get("report_json"))
        or _parse_report(
            (jdir / "last_message.json").read_text(encoding="utf-8", errors="replace")
            if (jdir / "last_message.json").exists()
            else None
        ),
    }


@mcp.tool()
def codex_cancel(job_id: str) -> dict[str, Any]:
    """Terminate a running Codex job process group and release its directory lock."""
    job = get_job(job_id, reconcile=True)
    if job is None:
        return {"error": f"Job not found: {job_id}"}

    if job["status"] not in ACTIVE_STATUSES:
        return {
            "job_id": job_id,
            "status": job["status"],
            "message": f"Job is already finished with status={job['status']}.",
        }

    pgid = job.get("pgid")
    pid = job.get("pid")
    update_job(job_id, status="canceled", error="Canceled via codex_cancel", finished_at=time.time())

    target_pgid = pgid or pid
    if target_pgid and target_pgid > 0:
        try:
            os.killpg(target_pgid, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and is_process_alive(pgid, pid):
            time.sleep(0.2)
        if is_process_alive(pgid, pid):
            try:
                os.killpg(target_pgid, signal.SIGKILL)
            except OSError:
                pass

    return {"job_id": job_id, "status": "canceled", "message": "Job terminated and lock released."}


@mcp.tool()
def workspace_diff(
    cwd: str,
    job_id: str | None = None,
    file_path: str | None = None,
    max_chars: int = 24000,
) -> dict[str, Any]:
    """Inspect Git changes relative to a job's baseline snapshot or current HEAD."""
    norm_cwd = os.path.realpath(os.path.expanduser(cwd))
    if not os.path.isdir(norm_cwd):
        return {"error": f"Working directory does not exist: {norm_cwd}"}

    baseline_json: str | None = None
    if job_id:
        job = get_job(job_id, reconcile=False)
        if job is None:
            return {"error": f"Job not found: {job_id}"}
        baseline_json = job.get("baseline_json")

    return compute_workspace_diff(
        cwd=norm_cwd,
        baseline_json=baseline_json,
        file_path=file_path,
        max_chars=max(1000, min(int(max_chars), 60000)),
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI options for transport selection and HTTP binding."""
    parser = argparse.ArgumentParser(
        description="Run the codex-bridge MCP server over streamable-http or stdio."
    )
    parser.add_argument(
        "--transport",
        choices=("streamable-http", "stdio"),
        default=DEFAULT_TRANSPORT if DEFAULT_TRANSPORT in ("streamable-http", "stdio") else "streamable-http",
        help="MCP transport protocol (default: streamable-http or CODEX_BRIDGE_TRANSPORT).",
    )
    parser.add_argument(
        "--host",
        default=HOST,
        help="Bind host for streamable-http transport (default: 127.0.0.1 or CODEX_BRIDGE_HOST).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=PORT,
        help="Bind port for streamable-http transport (default: 8765 or CODEX_BRIDGE_PORT).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Start the MCP server using the selected transport."""
    load_env_file()
    args = parse_args(argv)
    if args.transport == "stdio":
        mcp.run(transport="stdio")
        return
    mcp.run(
        transport="streamable-http",
        host=args.host,
        port=args.port,
        streamable_http_path="/mcp",
    )


if __name__ == "__main__":
    main()
