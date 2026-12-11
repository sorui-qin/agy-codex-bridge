"""SQLite job store, directory write-locking, and Git baseline/diff helpers."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

DEFAULT_ENV_FILE = "~/.config/codex-mcp-bridge/env"
DEFAULT_STATE_DIR = "~/.local/state/codex-mcp-bridge"

STATE_ROOT = Path(
    os.path.expanduser(os.environ.get("CODEX_BRIDGE_STATE_DIR", DEFAULT_STATE_DIR))
)
DB_PATH = STATE_ROOT / "jobs.db"
JOBS_DIR = STATE_ROOT / "jobs"

ACTIVE_STATUSES = ("queued", "running")


def load_env_file(env_path: Path | None = None) -> None:
    """Load key=value overrides from an optional env file without clobbering existing env vars."""
    target = (
        env_path
        if env_path is not None
        else Path(
            os.path.expanduser(
                os.environ.get("CODEX_BRIDGE_ENV_FILE", DEFAULT_ENV_FILE)
            )
        )
    )
    if not target.is_file():
        return

    for raw_line in target.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        os.environ.setdefault(key, val)


def _state_root() -> Path:
    """Resolve current state root directory dynamically."""
    override = os.environ.get("CODEX_BRIDGE_STATE_DIR", "").strip()
    if override:
        return Path(os.path.expanduser(override))
    return STATE_ROOT


def _db_path() -> Path:
    """Resolve current SQLite database path dynamically."""
    return _state_root() / "jobs.db"


def _jobs_dir() -> Path:
    """Resolve current jobs artifact directory dynamically."""
    return _state_root() / "jobs"


def ensure_state_dirs() -> None:
    """Create state root and jobs directories if missing."""
    _state_root().mkdir(parents=True, exist_ok=True)
    _jobs_dir().mkdir(parents=True, exist_ok=True)


def job_dir(job_id: str) -> Path:
    """Return the artifact directory path for a job."""
    return _jobs_dir() / job_id


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    """Open a WAL-mode SQLite connection with schema initialized."""
    ensure_state_dirs()
    conn = sqlite3.connect(_db_path(), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    try:
        init_schema(conn)
        yield conn
    finally:
        conn.close()


def init_schema(conn: sqlite3.Connection) -> None:
    """Create the jobs table and indexes if they do not exist."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            job_id TEXT PRIMARY KEY,
            cwd TEXT NOT NULL,
            mode TEXT NOT NULL,
            action TEXT NOT NULL,
            parent_job_id TEXT,
            session_id TEXT,
            status TEXT NOT NULL,
            pid INTEGER,
            pgid INTEGER,
            exit_code INTEGER,
            sandbox TEXT,
            model TEXT,
            prompt_preview TEXT,
            baseline_json TEXT,
            report_json TEXT,
            error TEXT,
            created_at REAL,
            started_at REAL,
            finished_at REAL,
            updated_at REAL
        );
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_cwd_status ON jobs (cwd, mode, status);"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs (created_at DESC);"
    )


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    """Convert a SQLite row to a plain dict."""
    return dict(row) if row is not None else None


def is_process_alive(pgid: int | None, pid: int | None) -> bool:
    """Check whether a worker process group or PID is still alive."""
    target = pgid or pid
    if not target or target <= 0:
        return False
    try:
        os.kill(target, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def reconcile_job_row(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    """Reconcile a potentially stale running/queued job against OS process liveness."""
    job = dict(row)
    if job["status"] not in ACTIVE_STATUSES:
        return job

    pgid = job.get("pgid")
    pid = job.get("pid")
    now = time.time()

    # Allow a brief startup grace window before a newly queued job records its PID.
    if not pid and not pgid:
        if now - (job.get("created_at") or now) < 10.0:
            return job
        dead = True
    else:
        dead = not is_process_alive(pgid, pid)

    if dead and job.get("finished_at") is None:
        conn.execute(
            """
            UPDATE jobs
            SET status = 'failed',
                error = COALESCE(NULLIF(error, ''), 'worker process exited unexpectedly'),
                finished_at = ?,
                updated_at = ?
            WHERE job_id = ? AND status IN ('queued', 'running')
            """,
            (now, now, job["job_id"]),
        )
        refreshed = conn.execute(
            "SELECT * FROM jobs WHERE job_id = ?", (job["job_id"],)
        ).fetchone()
        return dict(refreshed) if refreshed is not None else job
    return job


def insert_job(job: dict[str, Any]) -> None:
    """Insert a new job record into SQLite."""
    with get_conn() as conn:
        cols = list(job.keys())
        placeholders = ", ".join("?" for _ in cols)
        col_list = ", ".join(cols)
        conn.execute(
            f"INSERT INTO jobs ({col_list}) VALUES ({placeholders})",
            [job[c] for c in cols],
        )


def update_job(job_id: str, **fields: Any) -> None:
    """Update specific fields on an existing job record."""
    if not fields:
        return
    fields["updated_at"] = time.time()
    assignments = ", ".join(f"{k} = ?" for k in fields)
    values = list(fields.values()) + [job_id]
    with get_conn() as conn:
        conn.execute(f"UPDATE jobs SET {assignments} WHERE job_id = ?", values)


def get_job(job_id: str, reconcile: bool = True) -> dict[str, Any] | None:
    """Fetch a single job by ID, optionally reconciling stale process state."""
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            return None
        return reconcile_job_row(conn, row) if reconcile else dict(row)


def list_jobs(limit: int = 10, reconcile: bool = True) -> list[dict[str, Any]]:
    """Fetch recent jobs ordered newest first."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        if reconcile:
            return [reconcile_job_row(conn, r) for r in rows]
        return [dict(r) for r in rows]


def acquire_or_check_write_lock(cwd: str) -> str | None:
    """Return active write job_id for cwd if locked, or None if free (after stale cleanup)."""
    norm_cwd = os.path.realpath(cwd)
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM jobs
            WHERE cwd = ? AND mode = 'write' AND status IN ('queued', 'running')
            ORDER BY created_at DESC
            """,
            (norm_cwd,),
        ).fetchall()
        for row in rows:
            reconciled = reconcile_job_row(conn, row)
            if reconciled["status"] in ACTIVE_STATUSES:
                return reconciled["job_id"]
    return None


def _run_git(cwd: str, args: list[str], timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
    """Run a git command safely without raising on non-zero return codes."""
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _parse_porcelain(output: str) -> dict[str, str]:
    """Map repo-relative paths from `git status --porcelain` to status codes."""
    entries: dict[str, str] = {}
    for line in output.splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        path = line[3:].strip()
        if " -> " in path:
            path = path.split(" -> ", 1)[1].strip()
        entries[path] = code
    return entries


def capture_git_baseline(cwd: str) -> dict[str, Any]:
    """Capture Git repository metadata and pre-existing dirty files before a task runs."""
    probe = _run_git(cwd, ["rev-parse", "--is-inside-work-tree"])
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        return {
            "is_git_repo": False,
            "head_commit": None,
            "branch": None,
            "dirty_files": {},
        }

    head = _run_git(cwd, ["rev-parse", "HEAD"]).stdout.strip() or None
    branch = _run_git(cwd, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip() or None
    porcelain = _run_git(cwd, ["status", "--porcelain"]).stdout
    return {
        "is_git_repo": True,
        "head_commit": head,
        "branch": branch,
        "dirty_files": _parse_porcelain(porcelain),
    }


def compute_workspace_diff(
    cwd: str,
    baseline_json: str | None = None,
    file_path: str | None = None,
    max_chars: int = 24000,
) -> dict[str, Any]:
    """Compute current Git status, baseline comparison, and truncated diff for review."""
    norm_cwd = os.path.realpath(cwd)
    baseline: dict[str, Any] = {}
    if baseline_json:
        try:
            baseline = json.loads(baseline_json)
        except json.JSONDecodeError:
            baseline = {}

    probe = _run_git(norm_cwd, ["rev-parse", "--is-inside-work-tree"])
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        return {
            "cwd": norm_cwd,
            "is_git_repo": False,
            "message": "Directory is not a Git repository.",
        }

    current_head = _run_git(norm_cwd, ["rev-parse", "HEAD"]).stdout.strip() or None
    current_branch = _run_git(norm_cwd, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip() or None
    porcelain_out = _run_git(norm_cwd, ["status", "--porcelain"]).stdout
    current_dirty = _parse_porcelain(porcelain_out)

    baseline_dirty: dict[str, str] = baseline.get("dirty_files") or {}
    baseline_head = baseline.get("head_commit")

    new_or_changed_since_baseline = sorted(
        path for path, code in current_dirty.items() if path not in baseline_dirty or baseline_dirty[path] != code
    )
    untracked_files = sorted(
        path for path, code in current_dirty.items() if code == "??"
    )

    diff_target = [baseline_head] if baseline_head and baseline_head != current_head else ["HEAD"]
    if not current_head:
        diff_target = []

    stat_args = ["diff", *diff_target, "--stat"]
    diff_args = ["diff", *diff_target]
    if file_path:
        stat_args.extend(["--", file_path])
        diff_args.extend(["--", file_path])

    diff_stat = _run_git(norm_cwd, stat_args, timeout=15.0).stdout.strip()
    diff_text = _run_git(norm_cwd, diff_args, timeout=15.0).stdout

    truncated = False
    if len(diff_text) > max_chars:
        diff_text = diff_text[:max_chars] + f"\n... [truncated after {max_chars} chars]"
        truncated = True

    return {
        "cwd": norm_cwd,
        "is_git_repo": True,
        "branch": current_branch,
        "baseline_head": baseline_head,
        "current_head": current_head,
        "dirty_files": current_dirty,
        "changed_since_baseline": new_or_changed_since_baseline,
        "untracked_files": untracked_files,
        "diff_stat": diff_stat,
        "diff": diff_text,
        "truncated": truncated,
    }
