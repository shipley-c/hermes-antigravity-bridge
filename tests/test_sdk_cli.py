"""Unit tests for the public hermes_sdk plugin entry point and CLI commands."""

from __future__ import annotations

import importlib.util
import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path

from hermes_sdk import CliResult, Plugin
from hermes_sdk.testing import FakeServices, TestHost

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _load_plugin_module():
    mod_name = "hermes_antigravity_bridge_plugin_entry"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(
        mod_name,
        PLUGIN_ROOT / "__init__.py",
        submodule_search_locations=[str(PLUGIN_ROOT)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class TestSdkCli(unittest.TestCase):
    def test_exports_sdk_plugin_and_cli_commands(self) -> None:
        mod = _load_plugin_module()
        self.assertFalse(hasattr(mod, "register"))
        self.assertIsInstance(mod.plugin, Plugin)
        cmd_names = {ext.name for ext in mod.plugin.extensions if hasattr(ext, "name")}
        self.assertTrue(
            {
                "antigravity",
                "antigravity status",
                "antigravity start",
                "antigravity stop",
                "antigravity restart",
                "antigravity setup-kanban",
            }.issubset(cmd_names)
        )

    def test_status_json_uses_profile_services_in_isolation(self) -> None:
        mod = _load_plugin_module()
        port = _unused_loopback_port()
        with tempfile.TemporaryDirectory(prefix="agy-sdk-test-") as tmp:
            tmp_path = Path(tmp)
            services = FakeServices(
                profile_home=tmp_path,
                settings={
                    "agy_bin": str(tmp_path / "nonexistent-agy"),
                    "hub_port": port,
                    "workspace_dir": str(tmp_path),
                    "gemini_config_dir": str(tmp_path / "gemini"),
                },
            )
            with TestHost(mod.plugin, services=services) as host:
                result = host.run_command("antigravity status", ["--json"])
                self.assertIsInstance(result, CliResult)
                self.assertEqual(result.status, 0)
                payload = json.loads(result.text)
                self.assertFalse(payload["hub"]["running"])
                self.assertEqual(payload["hub"]["port"], port)
                self.assertEqual(payload["hub"]["workspace_dir"], str(tmp_path.resolve()))
                self.assertFalse(payload["kanban"]["mcp_configured"])
                self.assertFalse(payload["kanban"]["skill_installed"])
                self.assertEqual(
                    payload["kanban"]["mcp_config_path"],
                    str((tmp_path / "gemini" / "mcp_config.json").resolve()),
                )

    def test_setup_kanban_writes_only_into_configured_temp_dir(self) -> None:
        mod = _load_plugin_module()
        with tempfile.TemporaryDirectory(prefix="agy-sdk-setup-") as tmp:
            tmp_path = Path(tmp)
            gemini_dir = tmp_path / "gemini"
            services = FakeServices(
                profile_home=tmp_path,
                settings={
                    "gemini_config_dir": str(gemini_dir),
                },
            )
            with TestHost(mod.plugin, services=services) as host:
                result = host.run_command("antigravity setup-kanban", ["--json"])
                self.assertIsInstance(result, CliResult)
                self.assertEqual(result.status, 0)
                payload = json.loads(result.text)
                self.assertTrue(payload["ok"])
                self.assertTrue(payload["mcp_configured"])
                self.assertTrue(payload["skill_installed"])
                self.assertTrue((gemini_dir / "mcp_config.json").is_file())
                self.assertTrue((gemini_dir / "skills" / "hermes-kanban" / "SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()
