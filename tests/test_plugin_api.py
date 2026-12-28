"""FastAPI router tests for dashboard/plugin_api.py (HTTP + WebSocket proxy)."""

from __future__ import annotations

import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI, Request, WebSocket
from fastapi.testclient import TestClient
import uvicorn

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hermes_antigravity_bridge.hub_manager import HubManager
from dashboard import plugin_api


def _start_mock_upstream():
    """Run a tiny local FastAPI+uvicorn server mimicking `agy --hub`."""
    upstream_app = FastAPI()
    seen_requests: list[dict] = []
    seen_ws: list[dict] = []

    @upstream_app.get("/")
    async def index():
        from fastapi.responses import HTMLResponse

        return HTMLResponse(
            '<!doctype html><html><head><script src="/assets/main.js"></script></head><body>OK</body></html>',
            headers={
                "X-Frame-Options": "DENY",
                "Set-Cookie": "upstream_sid=abc; Path=/",
                "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
            },
        )

    @upstream_app.get("/no-csp")
    async def no_csp():
        from fastapi.responses import PlainTextResponse

        return PlainTextResponse("plain", headers={"X-Frame-Options": "DENY"})

    @upstream_app.get("/styles.css")
    async def styles():
        from fastapi.responses import Response

        return Response("body{background:url(/bg.png)}", media_type="text/css")

    @upstream_app.get("/redirect-me")
    async def redir(request: Request):
        from fastapi.responses import RedirectResponse

        port = request.url.port
        return RedirectResponse(url=f"http://localhost:{port}/next", status_code=302)

    @upstream_app.get("/echo-headers")
    async def echo(request: Request):
        seen_requests.append(dict(request.headers))
        return {"headers": dict(request.headers)}

    @upstream_app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        seen_ws.append(
            {
                "headers": dict(ws.headers),
                "subprotocols": list(ws.scope.get("subprotocols") or []),
            }
        )
        await ws.accept()
        msg = await ws.receive_text()
        await ws.send_text(f"echo:{msg}")
        await ws.close(code=1000)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])

    config = uvicorn.Config(upstream_app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    for _ in range(50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                break
        time.sleep(0.05)

    return port, server, thread, seen_requests, seen_ws


class TestPluginApiProxy(unittest.TestCase):
    def test_http_and_ws_proxy(self):
        port, server, thread, seen_requests, seen_ws = _start_mock_upstream()
        prefix = "/api/plugins/hermes-antigravity-bridge"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                hermes_home = tmp_path / "hermes"
                data_dir = hermes_home / "plugin-data" / "hermes-antigravity-bridge"
                data_dir.mkdir(parents=True)
                (data_dir / "hub-token").write_text("mock_hub_tok", encoding="utf-8")

                env_patch = {
                    "HERMES_HOME": str(hermes_home),
                    "HERMES_AGY_BRIDGE_HUB_PORT": str(port),
                    "HERMES_AGY_BRIDGE_GEMINI_CONFIG_DIR": str(tmp_path / "gemini"),
                }
                mgr = HubManager({"hub_port": port, "gemini_config_dir": str(tmp_path / "gemini")})

                fake_status = {
                    "running": True,
                    "port_open": True,
                    "token_present": True,
                    "pid": os.getpid(),
                    "port": port,
                    "agy_bin": None,
                    "agy_version": None,
                    "workspace_dir": str(tmp_path),
                    "auto_start": True,
                    "log_path": str(data_dir / "agy-hub.log"),
                }

                with mock.patch.dict(os.environ, env_patch, clear=False), mock.patch.object(
                    plugin_api, "_MANAGER", mgr
                ), mock.patch.object(mgr, "status", return_value=fake_status):
                    app = FastAPI()
                    app.state.auth_required = True
                    app.include_router(plugin_api.router, prefix=prefix)

                    with TestClient(app) as client:
                        # Gated mode omits direct_url while returning hub_url.
                        st = client.get(f"{prefix}/status").json()
                        self.assertTrue(st["running"])
                        self.assertEqual(st["auth_mode"], "gated")
                        self.assertEqual(st["hub_url"], f"{prefix}/hub/#t=mock_hub_tok")
                        self.assertEqual(st["direct_url"], "")

                        # Crafted X-Forwarded-Prefix is rejected to empty prefix.
                        st_evil = client.get(
                            f"{prefix}/status",
                            headers={"X-Forwarded-Prefix": r"/x</script>\evil.example"},
                        ).json()
                        self.assertEqual(st_evil["hub_url"], f"{prefix}/hub/#t=mock_hub_tok")

                        # Cross-origin POST is rejected with 403.
                        r_csrf = client.post(
                            f"{prefix}/kanban/setup",
                            headers={"Origin": "https://evil.example"},
                        )
                        self.assertEqual(r_csrf.status_code, 403)

                        # Control characters in path return 400 (not unhandled 500 InvalidURL).
                        r_bad = client.get(f"{prefix}/hub/a%09b")
                        self.assertEqual(r_bad.status_code, 400)

                        r_redir = client.get(f"{prefix}/hub", follow_redirects=False)
                        self.assertEqual(r_redir.status_code, 302)
                        self.assertEqual(r_redir.headers["location"], f"{prefix}/hub/")

                        r_html = client.get(f"{prefix}/hub/")
                        self.assertEqual(r_html.status_code, 200)
                        self.assertNotIn("x-frame-options", r_html.headers)
                        self.assertNotIn("set-cookie", r_html.headers)
                        self.assertEqual(r_html.headers.get("x-content-type-options"), "nosniff")
                        self.assertEqual(r_html.headers.get("cache-control"), "no-store")
                        self.assertNotIn("'none'", r_html.headers["content-security-policy"])
                        self.assertIn("'self'", r_html.headers["content-security-policy"])
                        self.assertIn(f'src="{prefix}/hub/assets/main.js"', r_html.text)
                        self.assertIn("window.__hermesAgyBridgeShim", r_html.text)

                        # Missing CSP still enforces fallback frame-ancestors + SAMEORIGIN + nosniff.
                        r_nocsp = client.get(f"{prefix}/hub/no-csp")
                        self.assertEqual(r_nocsp.status_code, 200)
                        self.assertEqual(r_nocsp.headers.get("x-content-type-options"), "nosniff")
                        self.assertEqual(r_nocsp.headers.get("x-frame-options"), "SAMEORIGIN")
                        self.assertIn("frame-ancestors 'self'", r_nocsp.headers.get("content-security-policy", ""))

                        r_css = client.get(f"{prefix}/hub/styles.css")
                        self.assertEqual(r_css.status_code, 200)
                        self.assertIn(f"url({prefix}/hub/bg.png)", r_css.text)

                        r_up_redir = client.get(f"{prefix}/hub/redirect-me", follow_redirects=False)
                        self.assertEqual(r_up_redir.status_code, 302)
                        self.assertEqual(r_up_redir.headers["location"], f"{prefix}/hub/next")

                        r_hdr = client.get(
                            f"{prefix}/hub/echo-headers",
                            headers={
                                "Cookie": "secret=1",
                                "Authorization": "Bearer secret",
                                "X-Hermes-Session-Token": "tok",
                            },
                        )
                        self.assertEqual(r_hdr.status_code, 200)
                        upstream_hdrs = r_hdr.json()["headers"]
                        self.assertEqual(upstream_hdrs["host"], f"localhost:{port}")
                        self.assertEqual(upstream_hdrs["origin"], f"http://localhost:{port}")
                        self.assertNotIn("cookie", upstream_hdrs)
                        self.assertNotIn("authorization", upstream_hdrs)
                        self.assertNotIn("x-hermes-session-token", upstream_hdrs)

                        # Mixed-case ticket subprotocol is stripped case-insensitively.
                        with client.websocket_connect(
                            f"{prefix}/hub/ws",
                            subprotocols=["hermes-plugin-v1", "Hermes-Plugin-Ticket.secret123"],
                        ) as ws:
                            ws.send_text("hello")
                            self.assertEqual(ws.receive_text(), "echo:hello")

                        self.assertTrue(seen_ws, "upstream websocket was not reached")
                        self.assertEqual(seen_ws[0]["headers"]["host"], f"localhost:{port}")
                        self.assertEqual(seen_ws[0]["headers"]["origin"], f"http://localhost:{port}")
                        self.assertEqual(seen_ws[0]["subprotocols"], [])

                        kb_res = client.post(f"{prefix}/kanban/setup")
                        self.assertEqual(kb_res.status_code, 200)
                        self.assertTrue(kb_res.json()["mcp_configured"])
        finally:
            server.should_exit = True
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
