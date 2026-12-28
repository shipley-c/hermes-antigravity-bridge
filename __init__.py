"""Hermes Agent plugin entry point for `hermes-antigravity-bridge`."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

_PLUGIN_ROOT = Path(__file__).resolve().parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

from hermes_antigravity_bridge.hub_manager import HubManager, HubManagerError  # noqa: E402
from hermes_antigravity_bridge.kanban_setup import get_kanban_setup_status, setup_kanban_bridge  # noqa: E402


def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2))


def _cmd_antigravity(args: argparse.Namespace) -> None:
    action = getattr(args, "agy_action", None) or "status"
    manager = HubManager()
    as_json = bool(getattr(args, "json", False))

    try:
        if action == "status":
            st = manager.status()
            kb = get_kanban_setup_status(_PLUGIN_ROOT)
            payload = {"hub": st, "kanban": kb}
            if as_json:
                _print_json(payload)
                return
            state = "running" if st["running"] else "stopped"
            print(f"agy --hub: {state} (port={st['port']}, pid={st['pid'] or '-'})")
            print(f"  agy_bin: {st['agy_bin'] or 'not found'} ({st['agy_version'] or 'unknown'})")
            print(f"  workspace: {st['workspace_dir']}")
            print(f"  log: {st['log_path']}")
            print(
                f"hermes-kanban MCP: {'configured' if kb['mcp_configured'] else 'not configured'} "
                f"(skill={'installed' if kb['skill_installed'] else 'missing'}, "
                f"gateway_sock={'found' if kb['gateway_sock_found'] else 'missing'})"
            )
            return

        if action == "start":
            st = manager.ensure_started()
            token = st.pop("token", "")
            show_url = bool(getattr(args, "show_url", False))
            if show_url and token:
                st["direct_url"] = f"http://127.0.0.1:{st['port']}/#t={token}"
            if as_json:
                _print_json(st)
                return
            print(f"agy --hub started on 127.0.0.1:{st['port']} (pid={st['pid']})")
            if show_url and token:
                print(f"  direct_url: http://127.0.0.1:{st['port']}/#t={token}")
            return

        if action == "stop":
            st = manager.stop()
            if as_json:
                _print_json(st)
                return
            print("agy --hub stopped." if st.get("stopped") else "agy --hub was not running.")
            return

        if action == "restart":
            st = manager.restart()
            token = st.pop("token", "")
            show_url = bool(getattr(args, "show_url", False))
            if show_url and token:
                st["direct_url"] = f"http://127.0.0.1:{st['port']}/#t={token}"
            if as_json:
                _print_json(st)
                return
            print(f"agy --hub restarted on 127.0.0.1:{st['port']} (pid={st['pid']})")
            if show_url and token:
                print(f"  direct_url: http://127.0.0.1:{st['port']}/#t={token}")
            return

        if action == "setup-kanban":
            res = setup_kanban_bridge(_PLUGIN_ROOT)
            if as_json:
                _print_json(res)
                return
            print(f"Configured hermes-kanban MCP in {res['mcp_config_path']}")
            print(f"Installed hermes-kanban skill in {res['skill_dir']}")
            print(f"Gateway socket: {res['gateway_sock_path']} ({'ready' if res['gateway_sock_found'] else 'not running'})")
            if not res["gateway_sock_found"]:
                print("Warning: Hermes gateway.sock was not found. Start `hermes gateway` before using Kanban tools.")
            return

        raise SystemExit(f"Unknown action: {action}")
    except (HubManagerError, OSError, ValueError) as exc:
        if as_json:
            _print_json({"ok": False, "error": str(exc)})
        else:
            print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


def _setup_cli(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="agy_action", metavar="ACTION")

    p_status = sub.add_parser("status", help="Show agy --hub and hermes-kanban MCP status")
    p_status.add_argument("--json", action="store_true", help="Output JSON")

    p_start = sub.add_parser("start", help="Start local agy --hub")
    p_start.add_argument("--json", action="store_true", help="Output JSON")
    p_start.add_argument("--show-url", action="store_true", help="Include loopback URL with #t= token")

    p_stop = sub.add_parser("stop", help="Stop managed agy --hub")
    p_stop.add_argument("--json", action="store_true", help="Output JSON")

    p_restart = sub.add_parser("restart", help="Restart managed agy --hub")
    p_restart.add_argument("--json", action="store_true", help="Output JSON")
    p_restart.add_argument("--show-url", action="store_true", help="Include loopback URL with #t= token")

    p_setup = sub.add_parser(
        "setup-kanban",
        help="Install hermes-kanban skill and MCP entry into Antigravity (~/.gemini/config)",
    )
    p_setup.add_argument("--json", action="store_true", help="Output JSON")


def register(ctx: Any) -> None:
    """Register the `hermes antigravity` CLI management subcommand."""
    ctx.register_cli_command(
        "antigravity",
        "Manage local Google Antigravity (agy --hub) and Kanban MCP bridge",
        _setup_cli,
        _cmd_antigravity,
        description="Control the local agy --hub process and configure Antigravity's hermes-kanban MCP bridge.",
    )
