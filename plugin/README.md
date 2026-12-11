# AGY Codex Bridge

Antigravity plugin bundling:

- **MCP Server (`codex-bridge`)**: Asynchronous Codex CLI job orchestration (`codex_submit`, `codex_resume`, `codex_status`, `codex_logs`, `codex_cancel`, `workspace_diff`).
- **Skill (`codex-collab`)**: Structured plan-gate, monitoring, bounded auto-fix (up to 3 rounds), and result interpretation workflow.
- **Rule (`rules/AGENTS.md`)**: Always-on collaboration policy splitting planning/review (Gemini) and implementation/execution (Codex) whenever the `codex-bridge` MCP server is available.

Toggle this plugin on or off from Antigravity's **Customizations** page to enable or disable the entire collaboration stack as a single unit.
