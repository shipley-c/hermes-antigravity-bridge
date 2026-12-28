---
name: hermes-kanban
description: >-
  Manage Hermes Agent Kanban boards, tasks, comments, attachments, dispatches,
  active workers, runs, and orchestration settings using the hermes-kanban MCP tools.
---

# Hermes Kanban Skill

Use the `hermes-kanban` MCP server (`kanban_read`, `kanban_write`, `kanban_file`) to inspect and orchestrate Hermes Kanban work on this machine via the local Hermes HTTP API without guessing endpoints or shelling out to `hermes`.

## Available Tools

- **`kanban_read({ path, query? })`** — `GET /api/plugins/kanban/<path>`
- **`kanban_write({ method, path, query?, body? })`** — `POST` / `PATCH` / `PUT` / `DELETE /api/plugins/kanban/<path>`
- **`kanban_file({ action, file_path, task_id?, attachment_id?, board? })`** — Upload or download task attachments (`file_path` inside the configured workspace or temp root)

Read [references/api.md](./references/api.md) (or MCP resource `kanban://api-reference`) for the HTTP routes, query parameters, and exact JSON request bodies.

## Common Workflow

1. **Inspect board:** `kanban_read({ path: "board" })` (add `query: { board: "<slug>" }` to target a non-active board, or `include_archived: true`).
2. **List boards / assignees / profiles:** `kanban_read({ path: "boards" })`, `kanban_read({ path: "assignees" })`, `kanban_read({ path: "profiles" })`.
3. **Create a task:** `kanban_write({ method: "POST", path: "tasks", body: { title: "...", body: "...", assignee: "...", priority: 0 } })`.
4. **Update / move / complete a task:** `kanban_write({ method: "PATCH", path: "tasks/<task_id>", body: { status: "ready" | "in_progress" | "review" | "done" | "blocked", summary: "..." } })`.
5. **Comment on a task:** `kanban_write({ method: "POST", path: "tasks/<task_id>/comments", body: { body: "..." } })`.
6. **Dispatch queued work:** `kanban_write({ method: "POST", path: "dispatch", query: { dry_run: false } })`.
7. **Monitor & control runs:** `kanban_read({ path: "workers/active" })`, `kanban_read({ path: "runs/<run_id>/inspect" })`, `kanban_read({ path: "tasks/<task_id>/log", query: { tail: 20000 } })`, `kanban_write({ method: "POST", path: "runs/<run_id>/terminate", body: { reason: "..." } })`.

## Handling Errors

- **Gateway socket unreachable**: The local `hermes-kanban` MCP authenticates via `$HERMES_HOME/gateway.sock` (single-use `native-http` tickets) and auto-discovers the Hermes HTTP port. Tell the user to check `hermes gateway status` if the socket is missing or not ready.
- **`HTTP 401 Unauthorized`**: The single-use `native-http` ticket was rejected or expired. Ensure `hermes gateway` is running as the same Linux user on this host.
- **`file_path` rejected**: `kanban_file` only reads/writes regular files inside the configured workspace root (default `~/projects` if present, plus the system temp directory), rejects symbolic links, and refuses sensitive dotfiles and directories such as `.ssh`, `.gnupg`, `.env*`, `.hermes`, `.gemini`, and `auth.json`.
- **Destructive actions** (`DELETE boards/{slug}?delete=true`, `DELETE tasks/{task_id}`, `POST tasks/bulk`, `runs/{run_id}/terminate`): Confirm with the user before deleting data or terminating unrelated runs.
