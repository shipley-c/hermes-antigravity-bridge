"""hermes-antigravity-bridge: local Google Antigravity (agy --hub) and Kanban API bridge for Hermes Agent."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


PLUGIN_ID = "hermes-antigravity-bridge"
DEFAULT_HUB_PORT = 4400
DEFAULT_KANBAN_URL = "http://127.0.0.1:9120"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def get_hermes_home() -> Path:
    """Resolve the active Hermes home directory without touching private internals."""
    raw = os.environ.get("HERMES_HOME", "").strip()
    if raw:
        return Path(raw).expanduser()
    try:
        from hermes_constants import get_hermes_home as _get_hermes_home

        return Path(_get_hermes_home())
    except Exception:
        return Path.home() / ".hermes"


def default_workspace_dir() -> str:
    """Return ~/projects when it exists, otherwise ~."""
    projects = Path.home() / "projects"
    if projects.is_dir():
        return str(projects)
    return str(Path.home())


def validate_kanban_url(raw: str) -> str:
    """Validate that a Kanban API base URL is an http(s) loopback origin with no creds/query/fragment."""
    cleaned = str(raw or "").strip().rstrip("/")
    if not cleaned:
        raise ValueError("kanban_url must not be empty")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError(f"kanban_url scheme must be http or https, got {parsed.scheme!r}")
    if parsed.username or parsed.password:
        raise ValueError("kanban_url must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("kanban_url must not contain query parameters or fragments")
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(f"kanban_url host must be loopback (127.0.0.1, localhost, or ::1), got {parsed.hostname!r}")
    return cleaned


def _read_yaml_config(hermes_home: Path) -> dict[str, Any]:
    try:
        from hermes_cli.config import load_config

        cfg = load_config()
        if isinstance(cfg, dict):
            return cfg
    except Exception:
        pass
    cfg_path = hermes_home / "config.yaml"
    if cfg_path.is_file():
        try:
            import yaml

            loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return loaded
        except Exception:
            pass
    return {}


def _extract_plugin_settings(raw_cfg: dict[str, Any]) -> dict[str, Any]:
    plugins = raw_cfg.get("plugins")
    if not isinstance(plugins, dict):
        return {}
    entries = plugins.get("entries")
    if isinstance(entries, dict):
        entry = entries.get(PLUGIN_ID)
        if isinstance(entry, dict):
            for key in ("settings", "config"):
                sub = entry.get(key)
                if isinstance(sub, dict):
                    return dict(sub)
    direct = plugins.get(PLUGIN_ID)
    if isinstance(direct, dict):
        return dict(direct)
    return {}


def _parse_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lower = value.strip().lower()
        if lower in {"1", "true", "yes", "on"}:
            return True
        if lower in {"0", "false", "no", "off"}:
            return False
    return default


def _parse_port(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        port = int(value)
        if 1 <= port <= 65535:
            return port
    except (TypeError, ValueError):
        pass
    return default


def _normalize_dir_path(raw: str) -> str:
    p = Path(str(raw)).expanduser()
    try:
        return str(p.resolve())
    except OSError:
        return str(p)


def _parse_path_list(raw: Any) -> list[str]:
    if isinstance(raw, str):
        items = [p for p in raw.split(":") if p.strip()]
    elif isinstance(raw, (list, tuple, set)):
        items = [str(p) for p in raw if str(p).strip()]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        resolved = _normalize_dir_path(item)
        if resolved not in seen:
            seen.add(resolved)
            out.append(resolved)
    return out


def _env_first(*names: str) -> str:
    for name in names:
        val = os.environ.get(name)
        if val is not None and val.strip() != "":
            return val.strip()
    return ""


def load_plugin_config(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Load merged config with precedence: defaults < config.yaml < HERMES_AGY_BRIDGE_* env < overrides."""
    hermes_home = get_hermes_home()
    raw_cfg = _read_yaml_config(hermes_home)
    settings = _extract_plugin_settings(raw_cfg)
    ov = {k: v for k, v in (overrides or {}).items() if v is not None}

    agy_bin_explicit = bool(ov.get("agy_bin") or _env_first("HERMES_AGY_BRIDGE_BIN") or settings.get("agy_bin"))
    agy_bin = ov.get("agy_bin") if "agy_bin" in ov else (_env_first("HERMES_AGY_BRIDGE_BIN") or settings.get("agy_bin") or "")

    hub_port_raw = (
        ov.get("hub_port")
        if "hub_port" in ov
        else (_env_first("HERMES_AGY_BRIDGE_HUB_PORT") or settings.get("hub_port"))
    )
    hub_port = _parse_port(hub_port_raw, DEFAULT_HUB_PORT)

    raw_workspace_env = _env_first("HERMES_AGY_BRIDGE_WORKSPACE_DIR")
    workspace_explicit = bool(ov.get("workspace_dir") or raw_workspace_env or settings.get("workspace_dir"))
    raw_workspace = (
        ov.get("workspace_dir")
        if "workspace_dir" in ov
        else (raw_workspace_env or settings.get("workspace_dir") or default_workspace_dir())
    )
    workspace_dir = _normalize_dir_path(str(raw_workspace))

    extra_dirs = _parse_path_list(ov.get("extra_dirs") if "extra_dirs" in ov else settings.get("extra_dirs"))

    if "auto_start" in ov:
        auto_start = _parse_bool(ov["auto_start"], True)
    else:
        auto_start_env = _env_first("HERMES_AGY_BRIDGE_AUTO_START")
        auto_start_raw: Any = auto_start_env if auto_start_env != "" else settings.get("auto_start", True)
        auto_start = _parse_bool(auto_start_raw, True)

    raw_kanban_url = (
        ov.get("kanban_url")
        if "kanban_url" in ov
        else (_env_first("HERMES_AGY_BRIDGE_KANBAN_URL") or settings.get("kanban_url") or DEFAULT_KANBAN_URL)
    )
    kanban_url = validate_kanban_url(str(raw_kanban_url))

    raw_gemini_dir = (
        ov.get("gemini_config_dir")
        if "gemini_config_dir" in ov
        else (
            _env_first("HERMES_AGY_BRIDGE_GEMINI_CONFIG_DIR")
            or settings.get("gemini_config_dir")
            or str(Path.home() / ".gemini" / "config")
        )
    )
    gemini_config_dir = _normalize_dir_path(str(raw_gemini_dir))

    return {
        "hermes_home": str(hermes_home),
        "agy_bin": str(agy_bin).strip(),
        "agy_bin_explicit": agy_bin_explicit,
        "hub_port": hub_port,
        "workspace_dir": workspace_dir,
        "workspace_explicit": workspace_explicit,
        "extra_dirs": extra_dirs,
        "auto_start": auto_start,
        "kanban_url": kanban_url,
        "gemini_config_dir": gemini_config_dir,
    }
