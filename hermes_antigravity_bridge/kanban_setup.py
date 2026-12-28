"""Configure Google Antigravity (`~/.gemini/config`) to talk to the local Hermes Kanban API."""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
from pathlib import Path
from typing import Any

from hermes_antigravity_bridge import DEFAULT_KANBAN_URL, load_plugin_config, validate_kanban_url


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_copy_file(src: Path, dst: Path, mode: int = 0o644) -> None:
    """Copy *src* to *dst* atomically without following a symlink at *dst*."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    data = src.read_bytes()
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", dir=str(dst.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_name, dst)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def find_gateway_socket(hermes_home: Path) -> tuple[str, bool]:
    """Return `(socket_path, exists_and_is_safe_socket)` for Hermes's local AF_UNIX control socket."""
    explicit = os.environ.get("HERMES_GATEWAY_SOCK", "").strip()
    if explicit:
        sock = Path(explicit).expanduser()
    else:
        pointer = hermes_home / "gateway.sock.path"
        sock = hermes_home / "gateway.sock"
        if pointer.exists() or pointer.is_symlink():
            try:
                pst = os.lstat(pointer)
                if not stat.S_ISLNK(pst.st_mode) and pst.st_uid == os.getuid():
                    target = pointer.read_text(encoding="utf-8").strip()
                    if target:
                        sock = Path(target).expanduser()
            except OSError:
                pass
    try:
        st = os.lstat(sock)
        safe = (
            stat.S_ISSOCK(st.st_mode)
            and st.st_uid == os.getuid()
            and (st.st_mode & 0o002) == 0
        )
        return str(sock), safe
    except OSError:
        return str(sock), False


def _resolve_node_command() -> str:
    which_node = shutil.which("node")
    if which_node:
        try:
            return str(Path(which_node).resolve())
        except OSError:
            return which_node
    return "node"


def _desired_mcp_entry(plugin_root: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    mcp_script = str((plugin_root / "mcp" / "hermes-kanban-mcp.mjs").resolve())
    env_cfg: dict[str, str] = {
        "HERMES_HOME": cfg["hermes_home"],
    }
    raw_kanban_url = cfg.get("kanban_url")
    if raw_kanban_url and raw_kanban_url != DEFAULT_KANBAN_URL:
        env_cfg["HERMES_KANBAN_URL"] = validate_kanban_url(str(raw_kanban_url))
    return {
        "command": _resolve_node_command(),
        "args": [mcp_script],
        "env": env_cfg,
    }


def get_kanban_setup_status(
    plugin_root: Path,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Inspect whether the hermes-kanban MCP server and skill are configured in Antigravity."""
    cfg = load_plugin_config(config)
    gemini_dir = Path(cfg["gemini_config_dir"])
    mcp_config_path = gemini_dir / "mcp_config.json"
    skill_dir = gemini_dir / "skills" / "hermes-kanban"

    want = _desired_mcp_entry(plugin_root, cfg)
    mcp_configured = False
    if mcp_config_path.is_file():
        try:
            raw = json.loads(mcp_config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                servers = raw.get("mcpServers")
                if isinstance(servers, dict):
                    cur = servers.get("hermes-kanban")
                    if isinstance(cur, dict):
                        cur_cmd = cur.get("command")
                        cmd_ok = cur_cmd == want["command"] or cur_cmd == "node"
                        mcp_configured = (
                            cmd_ok
                            and cur.get("args") == want["args"]
                            and cur.get("env") == want["env"]
                        )
        except (OSError, ValueError):
            mcp_configured = False

    skill_installed = (
        (skill_dir / "SKILL.md").is_file()
        and (skill_dir / "references" / "api.md").is_file()
    )
    sock_path, sock_found = find_gateway_socket(Path(cfg["hermes_home"]))

    return {
        "mcp_configured": mcp_configured,
        "skill_installed": skill_installed,
        "mcp_config_path": str(mcp_config_path),
        "skill_dir": str(skill_dir),
        "kanban_url": cfg["kanban_url"],
        "gateway_sock_path": sock_path,
        "gateway_sock_found": sock_found,
    }


def setup_kanban_bridge(
    plugin_root: Path,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Install the hermes-kanban skill and idempotently register `hermes-kanban` in mcp_config.json."""
    cfg = load_plugin_config(config)
    gemini_dir = Path(cfg["gemini_config_dir"])
    mcp_config_path = gemini_dir / "mcp_config.json"
    skill_dst = gemini_dir / "skills" / "hermes-kanban"
    skill_src = plugin_root / "skills" / "hermes-kanban"

    if not (skill_src / "SKILL.md").is_file():
        raise FileNotFoundError(f"Missing skill source: {skill_src / 'SKILL.md'}")

    (skill_dst / "references").mkdir(parents=True, exist_ok=True)
    _atomic_copy_file(skill_src / "SKILL.md", skill_dst / "SKILL.md")
    if (skill_src / "references" / "api.md").is_file():
        _atomic_copy_file(skill_src / "references" / "api.md", skill_dst / "references" / "api.md")

    existing: dict[str, Any] = {}
    if mcp_config_path.is_file():
        try:
            raw_text = mcp_config_path.read_text(encoding="utf-8").strip()
            if raw_text:
                parsed = json.loads(raw_text)
                if not isinstance(parsed, dict):
                    raise ValueError("mcp_config.json root must be a JSON object")
                existing = parsed
        except ValueError as exc:
            raise ValueError(f"Refusing to overwrite malformed {mcp_config_path}: {exc}") from exc

    servers = existing.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        existing["mcpServers"] = servers

    want = _desired_mcp_entry(plugin_root, cfg)
    if servers.get("hermes-kanban") != want:
        servers["hermes-kanban"] = want
        _atomic_write_json(mcp_config_path, existing)

    status = get_kanban_setup_status(plugin_root, cfg)
    status["ok"] = True
    return status
