---
name: codex-collab
description: >-
  Orchestrates Gemini (planning, code review, result interpretation) with
  Codex CLI (coding, running experiments, data analysis) via the codex-bridge MCP
  server. Use this skill for software development, research experiments, training runs,
  and data analysis tasks.
---

# Gemini × Codex Collaboration Workflow

Use Gemini for **planning, design, code review, and result interpretation**, and delegate **code implementation, execution, and data analysis** to Codex via the `codex-bridge` MCP tools (`codex_submit`, `codex_resume`, `codex_status`, `codex_logs`, `codex_cancel`, `workspace_diff`).

## Soft Constraint & Exceptions

- Default to delegating source edits, test runs, and experiment scripts to Codex.
- Keep flexibility: for urgent or trivial 1–2 line edits/configs—or when the user explicitly asks Gemini to edit directly—you may edit directly instead of spawning a Codex job.

## Standard Workflow

### 1. Plan Gate (Mandatory Before Dispatch)
1. Inspect relevant codebase files, configs, and recent logs using read-only tools.
2. Present a concise **Execution Plan** to the user covering:
   - Goal and acceptance criteria
   - Target files and expected deliverables/artifacts (plots, CSVs, checkpoints)
   - Commands/experiments Codex will run
   - Whether any extra writable directories (`add_dirs`) or non-default `sandbox` (`danger-full-access`) are needed
3. **Wait for explicit user approval** before calling `codex_submit`.

### 2. Dispatch Task
Call `codex_submit` with:
- `cwd`: Absolute path of the target project directory.
- `prompt`: Self-contained instruction including goal, scope boundaries, required verification commands, and artifact paths.
- `mode`: `"write"` (default; enforces one active writer per directory) or `"readonly"` (for pure log/result analysis).
- `wait_seconds`: `60` (default; returns immediately once finished, or returns `status="running"` with `job_id`).

### 3. Monitor Long-Running Jobs
If `codex_submit` returns `status: "running"`:
1. Report the `job_id` and initial progress to the user.
2. When monitoring is requested or appropriate, use `schedule` (every 2–5 minutes) to poll `codex_status(job_id)` and `codex_logs(job_id, stream="summary")` until completion, then stop polling.
3. Use `codex_cancel(job_id)` if the user asks to abort or a job is clearly stuck.

### 4. Review & Bounded Auto-Fix (Max 3 Rounds)
When Codex finishes:
1. Review `report` (`summary`, `changes`, `commands_run`, `metrics_and_findings`, `artifacts`, `open_issues`).
2. Inspect actual changes via `workspace_diff(cwd, job_id)` (or `read_file`) and examine generated plots/logs.
3. If tests fail, bugs exist, or deliverables deviate from the approved plan:
   - Call `codex_resume(job_id=..., prompt=...)` with exact files and fixes needed.
   - Allow up to **3 automatic review-and-fix rounds** without interrupting the user.

### 5. Escalate & Interpret Results
Stop auto-iteration and report to the user whenever:
- **3 auto-fix rounds** have been exhausted without resolving the issue;
- Fixing the issue requires changing the approved architecture or experiment design; or
- Execution succeeded and results/artifacts are ready—provide a clear **code review summary + deep interpretation of metrics/plots + recommended next steps**.
