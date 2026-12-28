"""Tests for HubManager, config validation, and kanban_setup."""

from __future__ import annotations

import json
import os
import socket
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hermes_antigravity_bridge import _parse_bool, _parse_port, load_plugin_config, validate_kanban_url
from hermes_antigravity_bridge.hub_manager import HubManager, HubManagerError, _append_redacted_log
from hermes_antigravity_bridge.kanban_setup import get_kanban_setup_status, setup_kanban_bridge


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _write_fake_agy(path: Path) -> None:
    script = """#!/usr/bin/env python3
import http.server
import signal
import sys

args = sys.argv[1:]
if "--version" in args:
    print("1.6.4-test")
    sys.exit(0)

port = 4400
if "--hub-port" in args:
    idx = args.index("--hub-port")
    port = int(args[idx + 1])

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")
    def log_message(self, *a):
        pass

httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)

def _stop(*_a):
    raise SystemExit(0)

signal.signal(signal.SIGTERM, _stop)
print(f"Open in your browser: http://localhost:{port}/#t=test_secret_tok_987", flush=True)
print("untrusted output http://evil.example/#t=spoofed_tok_should_be_ignored", flush=True)
print(f"debug http://127.0.0.1:{port}/?t=query_secret_123", flush=True)
print("debug Authorization: Bearer bearer_secret_456", flush=True)
httpd.serve_forever()
"""
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def test_hub_manager_start_reuse_redact_and_stop(tmp_path: Path):
    hermes_home = tmp_path / "hermes"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    fake_agy = tmp_path / "agy"
    _write_fake_agy(fake_agy)
    port = _free_port()

    mgr = HubManager(
        {
            "agy_bin": str(fake_agy),
            "hub_port": port,
            "workspace_dir": str(workspace),
        }
    )
    old_home = os.environ.get("HERMES_HOME")
    os.environ["HERMES_HOME"] = str(hermes_home)
    try:
        st0 = mgr.status()
        assert st0["running"] is False
        assert st0["agy_version"] == "1.6.4-test"

        started = mgr.ensure_started(timeout_s=10.0)
        assert started["running"] is True
        assert started["token"] == "test_secret_tok_987"
        pid = started["pid"]
        assert isinstance(pid, int) and pid > 0

        # Second call reuses the already-running instance and ignores spoofed #t= lines.
        reused = mgr.ensure_started(timeout_s=5.0)
        assert reused["pid"] == pid
        assert reused["token"] == "test_secret_tok_987"

        # Token file is 0600 and log file redacts #t=, ?t=, and Bearer.
        data_dir = hermes_home / "plugin-data" / "hermes-antigravity-bridge"
        token_file = data_dir / "hub-token"
        log_file = data_dir / "agy-hub.log"
        assert (token_file.stat().st_mode & 0o777) == 0o600
        log_text = log_file.read_text(encoding="utf-8")
        assert "#t=<REDACTED>" in log_text
        assert "test_secret_tok_987" not in log_text
        assert "spoofed_tok_should_be_ignored" not in log_text
        assert "query_secret_123" not in log_text
        assert "bearer_secret_456" not in log_text

        stopped = mgr.stop()
        assert stopped["stopped"] is True
        assert stopped["running"] is False
        assert not token_file.exists()
    finally:
        mgr.stop()
        if old_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = old_home


def test_hub_manager_missing_binary_and_log_symlink_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    monkeypatch.setattr("hermes_antigravity_bridge.hub_manager.Path.home", lambda: tmp_path / "no-home")
    mgr = HubManager({"agy_bin": str(tmp_path / "missing-agy"), "hub_port": _free_port()})
    with pytest.raises(HubManagerError):
        mgr.ensure_started(timeout_s=2.0)

    # Symlinked log file must be refused.
    target = tmp_path / "real.txt"
    target.write_text("orig", encoding="utf-8")
    link = tmp_path / "agy-hub.log"
    link.symlink_to(target)
    with pytest.raises(HubManagerError):
        _append_redacted_log(link, "hello\n")
    assert target.read_text(encoding="utf-8") == "orig"


def test_config_parsing_and_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    assert _parse_port(True, 4400) == 4400
    assert _parse_bool("", True) is True
    assert validate_kanban_url("http://127.0.0.1:9120/") == "http://127.0.0.1:9120"
    with pytest.raises(ValueError):
        validate_kanban_url("https://evil.example:9120")
    with pytest.raises(ValueError):
        validate_kanban_url("http://user:pass@127.0.0.1:9120")

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "no-hermes"))
    monkeypatch.setenv("HERMES_AGY_BRIDGE_AUTO_START", "")
    monkeypatch.setenv("HERMES_AGY_BRIDGE_HUB_PORT", "5555")
    cfg = load_plugin_config({"auto_start": False, "hub_port": 4444})
    assert cfg["auto_start"] is False
    assert cfg["hub_port"] == 4444


def test_kanban_setup_merges_mcp_config_copies_skills_atomically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    sock_path = tmp_path / "gw.sock"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(sock_path))
    (hermes_home / "gateway.sock.path").write_text(str(sock_path) + "\n", encoding="utf-8")

    gemini_dir = tmp_path / "gemini-cfg"
    gemini_dir.mkdir()
    mcp_path = gemini_dir / "mcp_config.json"
    mcp_path.write_text(
        json.dumps({"mcpServers": {"other": {"command": "echo", "args": ["hi"]}}, "customKey": 1}),
        encoding="utf-8",
    )

    # Pre-place a symlink at SKILL.md to confirm atomic copy does not overwrite its target.
    canary = tmp_path / "canary.txt"
    canary.write_text("do-not-overwrite", encoding="utf-8")
    skill_dir = gemini_dir / "skills" / "hermes-kanban"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").symlink_to(canary)

    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    try:
        cfg = {"gemini_config_dir": str(gemini_dir), "kanban_url": "http://127.0.0.1:9120"}
        before = get_kanban_setup_status(ROOT, cfg)
        assert before["mcp_configured"] is False
        assert before["gateway_sock_found"] is True

        after = setup_kanban_bridge(ROOT, cfg)
        assert after["ok"] is True
        assert after["mcp_configured"] is True
        assert after["skill_installed"] is True

        saved = json.loads(mcp_path.read_text(encoding="utf-8"))
        assert saved["customKey"] == 1
        assert saved["mcpServers"]["other"] == {"command": "echo", "args": ["hi"]}
        hk = saved["mcpServers"]["hermes-kanban"]
        assert Path(hk["command"]).name.startswith("node")
        assert hk["args"] == [str((ROOT / "mcp" / "hermes-kanban-mcp.mjs").resolve())]
        assert hk["env"] == {"HERMES_HOME": str(hermes_home)}
        assert (skill_dir / "SKILL.md").is_file() and not (skill_dir / "SKILL.md").is_symlink()
        assert canary.read_text(encoding="utf-8") == "do-not-overwrite"
        assert (skill_dir / "references" / "api.md").is_file()
    finally:
        sock.close()
