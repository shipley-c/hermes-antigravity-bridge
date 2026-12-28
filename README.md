# hermes-antigravity-bridge

![Google Antigravity Bridge](docs/banner.png)

A Hermes Agent community plugin that embeds **Google Antigravity** (`agy --hub`) directly inside the Hermes Agent UI and connects Antigravity to the local **Hermes Kanban HTTP API** on the same Linux machine.

## Why This Architecture?

### Why embed the stock `agy --hub` web UI as-is? (Terms of Service)
This plugin intentionally embeds Google Antigravity's official first-party `agy --hub` interface **unchanged** via a local reverse proxy rather than building a custom chat frontend, reverse-engineering internal endpoints, or extracting/reusing Antigravity OAuth credentials in third-party code. All authentication, session state, and model calls stay strictly inside Google's official `agy` runtime in compliance with Antigravity's Terms of Service.

### Why a custom thin Kanban MCP instead of Hermes's built-in Kanban MCP?
Hermes's bundled Kanban MCP registers a large set of per-action tool schemas that add substantial baseline context overhead (~10k+ tokens of tool definitions) to **every** Antigravity chat before the first message. By contrast, `mcp/hermes-kanban-mcp.mjs` exposes just **3 compact tools** (`kanban_read`, `kanban_write`, `kanban_file`) paired with an on-demand `kanban://api-reference` MCP resource and the `hermes-kanban` skill. That covers the entire `/api/plugins/kanban/*` HTTP API at a fraction of the context cost, authenticated over `$HERMES_HOME/gateway.sock` using single-use `native-http` tickets with zero static tokens.

## What It Includes

1. **Local `agy --hub` Supervisor & HTTP/WebSocket Reverse Proxy (`dashboard/plugin_api.py`, `hermes_antigravity_bridge/`)**
   - Manages the local `agy --hub --hub-port <port>` process on `127.0.0.1` with cross-process locking (`fcntl.flock`), verified PID/port ownership, process-group termination, and 60s cached `agy --version` lookups.
   - Extracts its `#t=<token>` launch secret once from the expected loopback startup URL into a `0600` file under `$HERMES_HOME/plugin-data/hermes-antigravity-bridge/`, redacts `#t=`, `?t=`, `#token=`, and `Bearer` tokens from logs, and rotates `agy-hub.log` at 5 MiB.
   - Reverse-proxies `/api/plugins/hermes-antigravity-bridge/hub/*` (HTTP, streaming, and WebSockets) to `127.0.0.1:<hub_port>` using a pooled `httpx.AsyncClient` with a no-store cookie jar, sanitized `Host`/`Origin`/`Set-Cookie` headers, same-origin `Origin` validation, `nosniff`, CSP `frame-ancestors` enforcement, bounded HTTP/WS I/O, linear-time HTML/CSS path rewriting, and Hermes Webapp `hermes-plugin-ticket.*` WebSocket ticket negotiation.

2. **Hermes UI Integration (`desktop/plugin.js`)**
   - Adds **Google Antigravity** (`/antigravity`) to the Hermes left navigation bar with a clean full-bleed embedded view.
   - Adds a compact `statusBar.right` control (`Antigravity`) to Start / Restart / Stop `agy --hub` and configure the Kanban MCP bridge (shown in the bottom bar on Classic, or Left Rail → System on Redesigned).

3. **Same-Box Kanban HTTP API Bridge (`mcp/hermes-kanban-mcp.mjs` + `skills/hermes-kanban/`)**
   - Zero-dependency Node stdio MCP server exposing 3 compact tools (`kanban_read`, `kanban_write`, `kanban_file`) and the `kanban://api-reference` resource against the local Hermes Kanban HTTP API (`/api/plugins/kanban/*`).
   - Authenticates every request via Hermes's local Unix domain socket (`$HERMES_HOME/gateway.sock`, `0600` same-user peer-credential boundary), minting a single-use 30-second `native-http` ticket and auto-discovering `api_origin` — zero static tokens or `.env` secrets required.

4. **CLI Subcommand (`hermes antigravity`)**
   - `hermes antigravity status [--json]`
   - `hermes antigravity start [--show-url]`
   - `hermes antigravity stop`
   - `hermes antigravity restart [--show-url]`
   - `hermes antigravity setup-kanban`

## Prerequisites

- Linux host running **Hermes Agent** (with `hermes gateway` active for `gateway.sock`)
- **Google Antigravity CLI** (`agy`) installed and accessible on `PATH` or via `agy_bin`
- **Node.js** (18+ recommended, for `mcp/hermes-kanban-mcp.mjs` and its built-in `node --test` suite)

## Installation

### From GitHub
```bash
hermes plugins install https://github.com/shipley-c/hermes-antigravity-bridge
hermes plugins enable hermes-antigravity-bridge
```

### Local Development Checkout
```bash
ln -s /path/to/hermes-antigravity-bridge ~/.hermes/plugins/hermes-antigravity-bridge
hermes plugins enable hermes-antigravity-bridge
```

After enabling `hermes-antigravity-bridge`, restart the Hermes gateway/webapp (`systemctl --user restart hermes-gateway`) or open **Capabilities / Hermes Market → Plugins** in the UI to enable the desktop half (`hermes-antigravity-bridge`).

### First-Time Sign-In (Headless / Remote Web UI)

Because `agy --hub` runs on the Linux host, Google's default OAuth callback expects a local browser on that machine (`127.0.0.1`). When accessing Hermes remotely via a web browser, click Antigravity's **"Trouble signing in?"** link to complete login in an external browser (or sign in once via a local browser / SSH port-forward on the Linux host). Once signed in, subsequent sessions stay authenticated inside the `agy` runtime.

## Configuring the Kanban MCP Bridge for Antigravity

Run once from the CLI (or click **Setup Kanban MCP** in the Hermes UI):

```bash
hermes antigravity setup-kanban
```

This does two things safely and idempotently:
1. Atomically copies `skills/hermes-kanban/` (`SKILL.md` + `references/api.md`) to `~/.gemini/config/skills/hermes-kanban/` (without following destination symlinks).
2. Adds `mcpServers["hermes-kanban"]` to `~/.gemini/config/mcp_config.json` pointing at `<plugin-dir>/mcp/hermes-kanban-mcp.mjs` using the resolved absolute `node` binary path when available, with `HERMES_HOME` (plus `HERMES_KANBAN_URL` only if a custom loopback `kanban_url` is configured; zero secrets written to disk).

## Configuration (`~/.hermes/config.yaml`)

Optional settings under `plugins.entries.hermes-antigravity-bridge.settings` (or `plugins.hermes-antigravity-bridge`):

```yaml
plugins:
  entries:
    hermes-antigravity-bridge:
      settings:
        agy_bin: ~/.local/bin/agy              # optional; auto-detected
        hub_port: 4400                         # default: 4400
        workspace_dir: ~/projects              # default: ~/projects if it exists, else ~
        extra_dirs: []                         # optional additional --add-dir paths
        auto_start: true                       # auto-start when opening /antigravity
        kanban_url: http://127.0.0.1:9120      # optional loopback override (auto-discovered via gateway.sock)
        gemini_config_dir: ~/.gemini/config    # Antigravity config directory
```

> **Note:** `agy --hub` runs as a chat-first web UI without a multi-project sidebar or Linux file tree. By default it launches in `~/projects` (or your configured `workspace_dir`), so any project folder underneath is accessible in conversation; use Hermes's own Files panel or a full IDE when you want a file explorer.

## Environment Variables

Precedence for plugin settings is `defaults < config.yaml < HERMES_AGY_BRIDGE_* env < programmatic overrides`.

| Variable | Purpose |
|---|---|
| `HERMES_AGY_BRIDGE_BIN` | Override path to the `agy` binary |
| `HERMES_AGY_BRIDGE_HUB_PORT` | Override local loopback port for `agy --hub` (`1..65535`) |
| `HERMES_AGY_BRIDGE_WORKSPACE_DIR` | Override primary `--add-dir` workspace directory |
| `HERMES_AGY_BRIDGE_AUTO_START` | Override `auto_start` (`true`/`false`; empty string is ignored) |
| `HERMES_AGY_BRIDGE_KANBAN_URL` | Override loopback `http(s)` Kanban API base URL (no creds/query/fragment) |
| `HERMES_AGY_BRIDGE_GEMINI_CONFIG_DIR` | Override Antigravity config directory (`~/.gemini/config`) |
| `HERMES_KANBAN_FILE_ROOTS` | Colon-separated allowed roots for `kanban_file` |
| `HERMES_KANBAN_WORKSPACE` | Primary workspace root for `kanban_file` (default: `~/projects` if present) |
| `HERMES_GATEWAY_SOCK` | Override path to Hermes's `gateway.sock` Unix socket |

## Testing

```bash
pytest --rootdir=tests -v tests/test_proxy_rewrite.py tests/test_hub_manager.py
env -u PYTHONPATH ~/.hermes/hermes-agent/venv/bin/python -m unittest discover -s tests -p test_plugin_api.py -v
PYTHONPATH=~/.hermes/hermes-agent ~/.hermes/hermes-agent/venv/bin/python -m unittest discover -s tests -p test_sdk_cli.py -v
node --test tests/test_kanban_mcp.mjs
hermes plugins validate . --require-sdk --install-deps
```

## Security Notes

- `agy --hub` is probed and proxied strictly on `127.0.0.1:<hub_port>` (ensure your `agy` CLI version binds loopback only; the plugin passes no external bind host).
- On disk, the `agy --hub` session token (`#t=...`) is stored in `$HERMES_HOME/plugin-data/hermes-antigravity-bridge/hub-token` (`0600`) and redacted in `agy-hub.log` (along with `?t=`, `#token=`, and `Bearer` tokens). In `gated` HTTP mode, `direct_url` is omitted from API responses while `hub_url` delivers `#t=` same-origin for iframe bootstrap.
- Common Hermes/cloud secret environment variables are scrubbed before spawning `agy --hub` and `agy --version`.
- All `/api/plugins/hermes-antigravity-bridge/*` HTTP and WebSocket routes rely on Hermes's built-in dashboard/webapp auth and `PluginApiWebSocketGate`, plus defense-in-depth `Origin`, `nosniff`, CSP `frame-ancestors`, and `Set-Cookie` stripping in the proxy.
- `mcp/hermes-kanban-mcp.mjs` uses single-use `native-http` tickets minted over `$HERMES_HOME/gateway.sock` (verifying socket ownership/type and profile match, disabling HTTP redirects, restricting `kanban_url` to loopback), canonicalizes `kanban_file` paths with symlink rejection (`O_NOFOLLOW` + atomic temp write), blocks sensitive dotfiles/directories, and enforces bounded read/write/timeout limits.

## License

MIT License — Copyright (c) 2026 Chris Shipley. See [LICENSE](LICENSE).
