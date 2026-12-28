"""Hermes Agent plugin entry point for `hermes-antigravity-bridge`."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from hermes_sdk import CliArgument, CliContext, CliResult, Plugin

from .hermes_antigravity_bridge.hub_manager import HubManager, HubManagerError
from .hermes_antigravity_bridge.kanban_setup import get_kanban_setup_status, setup_kanban_bridge

_PLUGIN_ROOT = Path(__file__).resolve().parent
_SETTING_KEYS = (
    "agy_bin",
    "hub_port",
    "workspace_dir",
    "extra_dirs",
    "auto_start",
    "kanban_url",
    "gemini_config_dir",
)

plugin = Plugin()


def _cli_config(ctx: CliContext) -> dict[str, Any]:
    overrides: dict[str, Any] = {"hermes_home": str(ctx.services.profile_home)}
    for key in _SETTING_KEYS:
        val = ctx.services.settings.get(key, None)
        if val is not None:
            overrides[key] = val
    return overrides


def _json_text(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2)


def _error_result(exc: Exception, *, as_json: bool) -> CliResult:
    if as_json:
        return CliResult(_json_text({"ok": False, "error": str(exc)}), status=1)
    return CliResult(f"Error: {exc}", status=1)


def _run_status(ctx: CliContext, *, as_json: bool) -> CliResult:
    try:
        cfg = _cli_config(ctx)
        st = HubManager(cfg).status()
        kb = get_kanban_setup_status(_PLUGIN_ROOT, cfg)
        if as_json:
            return CliResult(_json_text({"hub": st, "kanban": kb}), status=0)
        state = "running" if st["running"] else "stopped"
        lines = [
            f"agy --hub: {state} (port={st['port']}, pid={st['pid'] or '-'})",
            f"  agy_bin: {st['agy_bin'] or 'not found'} ({st['agy_version'] or 'unknown'})",
            f"  workspace: {st['workspace_dir']}",
            f"  log: {st['log_path']}",
            (
                f"hermes-kanban MCP: {'configured' if kb['mcp_configured'] else 'not configured'} "
                f"(skill={'installed' if kb['skill_installed'] else 'missing'}, "
                f"gateway_sock={'found' if kb['gateway_sock_found'] else 'missing'})"
            ),
        ]
        return CliResult("\n".join(lines), status=0)
    except (HubManagerError, OSError, ValueError) as exc:
        return _error_result(exc, as_json=as_json)


@plugin.cli_command(
    "antigravity",
    "Manage local Google Antigravity (agy --hub) and Kanban MCP bridge",
)
def _cmd_antigravity(ctx: CliContext, args: Mapping[str, object]) -> CliResult:
    del args
    return _run_status(ctx, as_json=False)


@plugin.cli_command(
    "antigravity status",
    "Show agy --hub and hermes-kanban MCP status",
    arguments=(CliArgument("--json", help="Output JSON", flag=True),),
)
def _cmd_status(ctx: CliContext, args: Mapping[str, object]) -> CliResult:
    return _run_status(ctx, as_json=bool(args.get("json", False)))


@plugin.cli_command(
    "antigravity start",
    "Start local agy --hub",
    arguments=(
        CliArgument("--json", help="Output JSON", flag=True),
        CliArgument("--show-url", help="Include loopback URL with #t= token", flag=True),
    ),
)
def _cmd_start(ctx: CliContext, args: Mapping[str, object]) -> CliResult:
    as_json = bool(args.get("json", False))
    show_url = bool(args.get("show_url", False))
    try:
        st = HubManager(_cli_config(ctx)).ensure_started()
        token = st.pop("token", "")
        if show_url and token:
            st["direct_url"] = f"http://127.0.0.1:{st['port']}/#t={token}"
        if as_json:
            return CliResult(_json_text(st), status=0)
        lines = [f"agy --hub started on 127.0.0.1:{st['port']} (pid={st['pid']})"]
        if show_url and token:
            lines.append(f"  direct_url: http://127.0.0.1:{st['port']}/#t={token}")
        return CliResult("\n".join(lines), status=0)
    except (HubManagerError, OSError, ValueError) as exc:
        return _error_result(exc, as_json=as_json)


@plugin.cli_command(
    "antigravity stop",
    "Stop managed agy --hub",
    arguments=(CliArgument("--json", help="Output JSON", flag=True),),
)
def _cmd_stop(ctx: CliContext, args: Mapping[str, object]) -> CliResult:
    as_json = bool(args.get("json", False))
    try:
        st = HubManager(_cli_config(ctx)).stop()
        if as_json:
            return CliResult(_json_text(st), status=0)
        msg = "agy --hub stopped." if st.get("stopped") else "agy --hub was not running."
        return CliResult(msg, status=0)
    except (HubManagerError, OSError, ValueError) as exc:
        return _error_result(exc, as_json=as_json)


@plugin.cli_command(
    "antigravity restart",
    "Restart managed agy --hub",
    arguments=(
        CliArgument("--json", help="Output JSON", flag=True),
        CliArgument("--show-url", help="Include loopback URL with #t= token", flag=True),
    ),
)
def _cmd_restart(ctx: CliContext, args: Mapping[str, object]) -> CliResult:
    as_json = bool(args.get("json", False))
    show_url = bool(args.get("show_url", False))
    try:
        st = HubManager(_cli_config(ctx)).restart()
        token = st.pop("token", "")
        if show_url and token:
            st["direct_url"] = f"http://127.0.0.1:{st['port']}/#t={token}"
        if as_json:
            return CliResult(_json_text(st), status=0)
        lines = [f"agy --hub restarted on 127.0.0.1:{st['port']} (pid={st['pid']})"]
        if show_url and token:
            lines.append(f"  direct_url: http://127.0.0.1:{st['port']}/#t={token}")
        return CliResult("\n".join(lines), status=0)
    except (HubManagerError, OSError, ValueError) as exc:
        return _error_result(exc, as_json=as_json)


@plugin.cli_command(
    "antigravity setup-kanban",
    "Install hermes-kanban skill and MCP entry into Antigravity (~/.gemini/config)",
    arguments=(CliArgument("--json", help="Output JSON", flag=True),),
)
def _cmd_setup_kanban(ctx: CliContext, args: Mapping[str, object]) -> CliResult:
    as_json = bool(args.get("json", False))
    try:
        res = setup_kanban_bridge(_PLUGIN_ROOT, _cli_config(ctx))
        if as_json:
            return CliResult(_json_text(res), status=0)
        lines = [
            f"Configured hermes-kanban MCP in {res['mcp_config_path']}",
            f"Installed hermes-kanban skill in {res['skill_dir']}",
            f"Gateway socket: {res['gateway_sock_path']} ({'ready' if res['gateway_sock_found'] else 'not running'})",
        ]
        if not res["gateway_sock_found"]:
            lines.append(
                "Warning: Hermes gateway.sock was not found. Start `hermes gateway` before using Kanban tools."
            )
        return CliResult("\n".join(lines), status=0)
    except (HubManagerError, OSError, ValueError) as exc:
        return _error_result(exc, as_json=as_json)
