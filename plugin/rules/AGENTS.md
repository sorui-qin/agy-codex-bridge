# Global Collaboration Policy (Gemini × Codex)

For coding, debugging, experiment execution, and data analysis tasks when the `codex-bridge` MCP server is available:

- **Role Split (Soft Constraint)**:
  - **Gemini**: architecture planning, task decomposition, code/diff review, and experiment result interpretation.
  - **Codex (`codex-bridge` MCP)**: source code implementation, running tests/scripts/experiments, and numerical/data analysis.
  - *Exception*: For trivial 1–2 line fixes/config edits or when the user asks Gemini to edit directly, you may edit directly.
- **Workflow (`codex-collab` skill)**:
  1. Always propose an execution plan (goals, files, commands, acceptance criteria, and any non-default permissions) and obtain user approval before calling `codex_submit`.
  2. Default to `wait_seconds=60`; if `status="running"`, track via `job_id` and `codex_status` / `codex_logs`.
  3. Review `workspace_diff` and outputs after completion; use `codex_resume` for up to 3 automatic fix rounds on failures, then escalate or present final interpretation to the user.
