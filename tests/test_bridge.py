from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = REPO_ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import job_runner  # noqa: E402
import server  # noqa: E402
import store  # noqa: E402


class EnvAndStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self._orig_state_dir = os.environ.get("CODEX_BRIDGE_STATE_DIR")
        os.environ["CODEX_BRIDGE_STATE_DIR"] = str(self.tmp_path / "state")

    def tearDown(self) -> None:
        if self._orig_state_dir is None:
            os.environ.pop("CODEX_BRIDGE_STATE_DIR", None)
        else:
            os.environ["CODEX_BRIDGE_STATE_DIR"] = self._orig_state_dir
        self._tmp.cleanup()

    def test_load_env_file_parses_quotes_comments_and_respects_precedence(self) -> None:
        env_file = self.tmp_path / "env"
        env_file.write_text(
            "\n".join(
                [
                    "# comment",
                    "FOO_BAR=hello",
                    'export QUOTED_VAL="world value"',
                    "SINGLE_VAL='single quote'",
                    "EXISTING_VAR=from_file",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"EXISTING_VAR": "from_process"}, clear=False):
            for key in ("FOO_BAR", "QUOTED_VAL", "SINGLE_VAL"):
                os.environ.pop(key, None)
            store.load_env_file(env_file)
            self.assertEqual(os.environ.get("FOO_BAR"), "hello")
            self.assertEqual(os.environ.get("QUOTED_VAL"), "world value")
            self.assertEqual(os.environ.get("SINGLE_VAL"), "single quote")
            self.assertEqual(os.environ.get("EXISTING_VAR"), "from_process")

    def test_job_lifecycle_and_write_lock_reconciliation(self) -> None:
        repo = self.tmp_path / "repo"
        repo.mkdir()
        now = time.time()
        job = {
            "job_id": "job001",
            "cwd": os.path.realpath(repo),
            "mode": "write",
            "action": "submit",
            "parent_job_id": None,
            "session_id": "sess-1",
            "status": "running",
            "pid": 99999999,
            "pgid": 99999999,
            "exit_code": None,
            "sandbox": "auto_review",
            "model": None,
            "prompt_preview": "test",
            "baseline_json": "{}",
            "report_json": None,
            "error": None,
            "created_at": now - 30,
            "started_at": now - 29,
            "finished_at": None,
            "updated_at": now - 29,
        }
        store.insert_job(job)

        # Dead PID should be reconciled to failed and release the write lock.
        with mock.patch.object(store, "is_process_alive", return_value=False):
            blocker = store.acquire_or_check_write_lock(str(repo))
            self.assertIsNone(blocker)
            fetched = store.get_job("job001", reconcile=False)
            assert fetched is not None
            self.assertEqual(fetched["status"], "failed")

        # Live PID should hold the write lock.
        store.insert_job({**job, "job_id": "job002", "pid": os.getpid(), "pgid": os.getpgrp()})
        with mock.patch.object(store, "is_process_alive", return_value=True):
            blocker = store.acquire_or_check_write_lock(str(repo))
            self.assertEqual(blocker, "job002")

        listed = store.list_jobs(limit=5, reconcile=False)
        self.assertEqual(len(listed), 2)

    def test_capture_baseline_and_compute_workspace_diff(self) -> None:
        repo = self.tmp_path / "gitrepo"
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
        tracked = repo / "hello.txt"
        tracked.write_text("line1\n", encoding="utf-8")
        subprocess.run(["git", "add", "hello.txt"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

        baseline = store.capture_git_baseline(str(repo))
        self.assertTrue(baseline["is_git_repo"])
        self.assertEqual(baseline["dirty_files"], {})

        tracked.write_text("line1\nline2\n", encoding="utf-8")
        (repo / "new_file.txt").write_text("extra\n", encoding="utf-8")

        import json

        diff_info = store.compute_workspace_diff(str(repo), baseline_json=json.dumps(baseline))
        self.assertIn("hello.txt", diff_info["changed_since_baseline"])
        self.assertIn("new_file.txt", diff_info["untracked_files"])
        self.assertIn("+line2", diff_info["diff"])


class JobRunnerTests(unittest.TestCase):
    def test_resolve_codex_bin_prefers_env_then_path(self) -> None:
        self.assertEqual(job_runner.resolve_codex_bin({"CODEX_BIN": "/opt/bin/codex", "PATH": "/usr/bin"}), "/opt/bin/codex")
        with mock.patch("shutil.which", return_value="/usr/local/bin/codex"):
            self.assertEqual(job_runner.resolve_codex_bin({"PATH": "/usr/local/bin"}), "/usr/local/bin/codex")
        with mock.patch("shutil.which", return_value=None):
            self.assertEqual(job_runner.resolve_codex_bin({"PATH": "/nonexistent"}), "codex")

    def test_build_child_env_proxy_behavior(self) -> None:
        # Unset CODEX_PROXY_URL should not inject any proxy.
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin"}, clear=True):
            env = job_runner._build_child_env()
            self.assertNotIn("HTTP_PROXY", env)
            self.assertNotIn("HTTPS_PROXY", env)
            self.assertIn("127.0.0.1", env["NO_PROXY"])

        # Live proxy port should set HTTP_PROXY / HTTPS_PROXY.
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        try:
            proxy_url = f"http://127.0.0.1:{port}"
            with mock.patch.dict(os.environ, {"PATH": "/usr/bin", "CODEX_PROXY_URL": proxy_url}, clear=True):
                env = job_runner._build_child_env()
                self.assertEqual(env.get("HTTP_PROXY"), proxy_url)
                self.assertEqual(env.get("HTTPS_PROXY"), proxy_url)
        finally:
            srv.close()

        # Closed proxy port should strip proxy vars.
        closed_url = f"http://127.0.0.1:{port}"
        with mock.patch.dict(
            os.environ,
            {"PATH": "/usr/bin", "CODEX_PROXY_URL": closed_url, "HTTP_PROXY": closed_url, "ALL_PROXY": closed_url},
            clear=True,
        ):
            env = job_runner._build_child_env()
            self.assertNotIn("HTTP_PROXY", env)
            self.assertNotIn("ALL_PROXY", env)

    def test_build_codex_argv_variants(self) -> None:
        base_job = {
            "action": "submit",
            "cwd": "/tmp/proj",
            "mode": "write",
            "sandbox": "auto_review",
            "model": "gpt-5-codex",
        }
        meta = {"add_dirs": ["/tmp/extra"], "images": ["/tmp/plot.png"], "is_git_repo": False}
        out = Path("/tmp/last.json")

        argv_auto = job_runner._build_codex_argv(base_job, meta, out, codex_bin="/usr/bin/codex")
        self.assertIn("--approve-for-me", argv_auto)
        self.assertIn("--skip-git-repo-check", argv_auto)
        self.assertEqual(argv_auto[0], "/usr/bin/codex")

        argv_ro = job_runner._build_codex_argv({**base_job, "mode": "readonly"}, {}, out, codex_bin="/usr/bin/codex")
        self.assertIn("read-only", argv_ro)

        argv_ws = job_runner._build_codex_argv({**base_job, "sandbox": "workspace-write"}, {}, out, codex_bin="/usr/bin/codex")
        self.assertIn("workspace-write", argv_ws)

        argv_danger = job_runner._build_codex_argv({**base_job, "sandbox": "danger-full-access"}, {}, out, codex_bin="/usr/bin/codex")
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", argv_danger)

        argv_resume = job_runner._build_codex_argv(
            {**base_job, "action": "resume", "session_id": "thread-123"},
            {"is_git_repo": True},
            out,
            codex_bin="/usr/bin/codex",
        )
        self.assertEqual(argv_resume[:3], ["/usr/bin/codex", "exec", "resume"])
        self.assertIn("thread-123", argv_resume)


class ServerAndSanitizationTests(unittest.TestCase):
    def test_parse_args_and_registered_tools(self) -> None:
        default_args = server.parse_args([])
        self.assertEqual(default_args.transport, "streamable-http")
        self.assertEqual(default_args.host, "127.0.0.1")
        self.assertEqual(default_args.port, 8765)

        stdio_args = server.parse_args(["--transport", "stdio"])
        self.assertEqual(stdio_args.transport, "stdio")

        custom_args = server.parse_args(["--transport", "streamable-http", "--host", "0.0.0.0", "--port", "9001"])
        self.assertEqual(custom_args.host, "0.0.0.0")
        self.assertEqual(custom_args.port, 9001)

        tool_names = set(server.mcp._tool_manager._tools.keys())
        self.assertEqual(
            tool_names,
            {"codex_submit", "codex_resume", "codex_status", "codex_logs", "codex_cancel", "workspace_diff"},
        )

    def test_repo_contains_no_machine_specific_leaks(self) -> None:
        forbidden = [
            "/home/" + "sorui",
            "My" + "computer",
            ":78" + "97",
            "hf-" + "mirror",
            "ana" + "conda3",
            "cuda-" + "12.8",
            "8422" + "20994",
        ]
        skip_dirs = {".git", ".venv", "__pycache__", ".pytest_cache"}
        for path in REPO_ROOT.rglob("*"):
            if not path.is_file():
                continue
            if any(part in skip_dirs for part in path.parts):
                continue
            if path.resolve() == Path(__file__).resolve():
                continue
            try:
                content = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            tokens = list(forbidden)
            if path.name != "uv.lock":
                tokens.append("78" + "97")
            for token in tokens:
                self.assertNotIn(token, content, f"Found forbidden token {token!r} in {path}")


if __name__ == "__main__":
    unittest.main()
