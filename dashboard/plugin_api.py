"""FastAPI routes for `hermes-antigravity-bridge`: supervise local `agy --hub`, configure Kanban MCP, and proxy HTTP/WS."""

from __future__ import annotations

import asyncio
import http.cookiejar
import logging
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx
from fastapi import APIRouter, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from starlette.background import BackgroundTask
from starlette.types import Message
import websockets
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

from hermes_antigravity_bridge import PLUGIN_ID  # noqa: E402
from hermes_antigravity_bridge.hub_manager import HubManager, HubManagerError  # noqa: E402
from hermes_antigravity_bridge.kanban_setup import get_kanban_setup_status, setup_kanban_bridge  # noqa: E402
from hermes_antigravity_bridge.proxy_rewrite import (  # noqa: E402
    append_frame_ancestors,
    rewrite_proxy_css,
    rewrite_proxy_html,
    rewrite_proxy_location,
    rewrite_upstream_location,
    sanitize_request_headers,
    sanitize_response_headers,
)

_log = logging.getLogger("hermes_antigravity_bridge.plugin_api")
router = APIRouter()

_NO_STORE = {"Cache-Control": "no-store, no-cache, must-revalidate"}
_MANAGER = HubManager()
_SAFE_PREFIX_RE = re.compile(r"^(?:/[A-Za-z0-9._~-]+)+$")
_SAFE_HOST_RE = re.compile(r"^(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::\d{1,5})?$")
_PATH_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_MAX_REQUEST_BODY_BYTES = 32 * 1024 * 1024
_MAX_REWRITE_BODY_BYTES = 8 * 1024 * 1024
_OFFLOAD_REWRITE_THRESHOLD = 64 * 1024
_MAX_WS_MESSAGE_BYTES = 16 * 1024 * 1024

_HTTP_CLIENT: httpx.AsyncClient | None = None
_HTTP_CLIENT_LOOP_ID: int | None = None


def get_manager() -> HubManager:
    return _MANAGER


class _NoStoreCookiePolicy(http.cookiejar.DefaultCookiePolicy):
    def set_ok(self, cookie: Any, request: Any) -> bool:
        return False

    def return_ok(self, cookie: Any, request: Any) -> bool:
        return False


def _get_http_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT, _HTTP_CLIENT_LOOP_ID
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_id = None
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed or _HTTP_CLIENT_LOOP_ID != loop_id:
        no_cookies = http.cookiejar.CookieJar(policy=_NoStoreCookiePolicy())
        _HTTP_CLIENT = httpx.AsyncClient(
            follow_redirects=False,
            cookies=no_cookies,
            timeout=httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0),
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=16),
        )
        _HTTP_CLIENT_LOOP_ID = loop_id
    return _HTTP_CLIENT


def _normalise_prefix(raw: str | None) -> str:
    if not raw:
        return ""
    cleaned = "/" + raw.strip().strip("/")
    if cleaned == "/":
        return ""
    if not _SAFE_PREFIX_RE.match(cleaned):
        return ""
    if any(seg in {".", ".."} for seg in cleaned.split("/") if seg):
        return ""
    return cleaned


def _base_path(request: Request) -> str:
    return _normalise_prefix(request.headers.get("x-forwarded-prefix"))


def _safe_host(raw_host: str | None) -> str:
    if not raw_host:
        return ""
    candidate = raw_host.strip()
    return candidate if _SAFE_HOST_RE.match(candidate) else ""


def _validate_origin(headers: Any, host: str) -> bool:
    """Reject cross-origin requests when an Origin header is supplied."""
    origin = headers.get("origin")
    if not origin:
        return True
    try:
        parsed = urlparse(origin)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    origin_netloc = parsed.netloc.lower()
    host_lower = (host or "").strip().lower()
    if origin_netloc == host_lower:
        return True
    # Allow localhost <-> 127.0.0.1 loopback equivalents on matching port.
    try:
        host_parsed = urlparse(f"http://{host_lower}")
        if (
            (parsed.hostname or "").lower() in _LOOPBACK_HOSTS
            and (host_parsed.hostname or "").lower() in _LOOPBACK_HOSTS
            and parsed.port == host_parsed.port
        ):
            return True
    except ValueError:
        return False
    return False


def _enforce_same_origin(request: Request) -> None:
    host = request.headers.get("host") or request.url.netloc
    if not _validate_origin(request.headers, host):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")


def _auth_mode(request: Request) -> str:
    state = getattr(getattr(request, "app", None), "state", None)
    return "gated" if bool(getattr(state, "auth_required", False)) else "loopback"


def _build_status_payload(
    request: Request,
    st: dict[str, Any],
    kanban: dict[str, Any],
    token: str = "",
) -> dict[str, Any]:
    base = _base_path(request)
    port = st["port"]
    running = bool(st.get("running"))
    auth_mode = _auth_mode(request)
    tok = token or (get_manager().read_token() if running else "")
    hub_url = f"{base}/api/plugins/{PLUGIN_ID}/hub/#t={tok}" if running and tok else ""
    direct_url = (
        f"http://127.0.0.1:{port}/#t={tok}"
        if running and tok and auth_mode != "gated"
        else ""
    )
    return {
        **st,
        "auth_mode": auth_mode,
        "hub_url": hub_url,
        "direct_url": direct_url,
        "kanban": kanban,
    }


def _apply_security_headers(out_headers: dict[str, str], frame_origins: list[str]) -> None:
    out_headers.setdefault("x-content-type-options", "nosniff")
    out_headers.setdefault("cache-control", "no-store")
    csp = out_headers.get("content-security-policy")
    if csp:
        next_csp = append_frame_ancestors(csp, frame_origins, insert_if_missing=True)
        if next_csp is not None:
            out_headers["content-security-policy"] = next_csp
    else:
        out_headers["content-security-policy"] = f"frame-ancestors {' '.join(frame_origins)}"
        out_headers["x-frame-options"] = "SAMEORIGIN"


async def _read_bounded_request_body(request: Request, limit: int) -> bytes | None:
    cl_raw = request.headers.get("content-length")
    if cl_raw:
        try:
            if int(cl_raw) > limit:
                return None
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


async def _read_bounded_upstream_body(resp: httpx.Response, limit: int) -> bytes | None:
    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.aiter_bytes():
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


@router.get("/status")
async def agy_status(request: Request) -> JSONResponse:
    st, kb = await asyncio.gather(
        asyncio.to_thread(get_manager().status),
        asyncio.to_thread(get_kanban_setup_status, _PLUGIN_ROOT),
    )
    return JSONResponse(_build_status_payload(request, st, kb), headers=_NO_STORE)


@router.post("/start")
async def agy_start(request: Request) -> JSONResponse:
    _enforce_same_origin(request)
    try:
        st = await asyncio.to_thread(get_manager().ensure_started)
    except HubManagerError as exc:
        _log.warning("agy --hub start failed: %s", exc)
        return JSONResponse(
            {"ok": False, "error": "Failed to start agy --hub; check gateway logs."},
            status_code=502,
            headers=_NO_STORE,
        )
    token = st.pop("token", "")
    kb = await asyncio.to_thread(get_kanban_setup_status, _PLUGIN_ROOT)
    payload = _build_status_payload(request, st, kb, token=token)
    payload["ok"] = True
    return JSONResponse(payload, headers=_NO_STORE)


@router.post("/stop")
async def agy_stop(request: Request) -> JSONResponse:
    _enforce_same_origin(request)
    st = await asyncio.to_thread(get_manager().stop)
    kb = await asyncio.to_thread(get_kanban_setup_status, _PLUGIN_ROOT)
    payload = _build_status_payload(request, st, kb)
    payload["ok"] = True
    return JSONResponse(payload, headers=_NO_STORE)


@router.post("/restart")
async def agy_restart(request: Request) -> JSONResponse:
    _enforce_same_origin(request)
    try:
        st = await asyncio.to_thread(get_manager().restart)
    except HubManagerError as exc:
        _log.warning("agy --hub restart failed: %s", exc)
        return JSONResponse(
            {"ok": False, "error": "Failed to restart agy --hub; check gateway logs."},
            status_code=502,
            headers=_NO_STORE,
        )
    token = st.pop("token", "")
    kb = await asyncio.to_thread(get_kanban_setup_status, _PLUGIN_ROOT)
    payload = _build_status_payload(request, st, kb, token=token)
    payload["ok"] = True
    return JSONResponse(payload, headers=_NO_STORE)


@router.get("/kanban/status")
async def kanban_status() -> JSONResponse:
    return JSONResponse(await asyncio.to_thread(get_kanban_setup_status, _PLUGIN_ROOT), headers=_NO_STORE)


@router.post("/kanban/setup")
async def kanban_setup(request: Request) -> JSONResponse:
    _enforce_same_origin(request)
    try:
        res = await asyncio.to_thread(setup_kanban_bridge, _PLUGIN_ROOT)
    except (OSError, ValueError) as exc:
        _log.warning("kanban setup failed: %s", exc)
        raise HTTPException(status_code=400, detail="Kanban MCP setup failed; check gateway logs.") from exc
    return JSONResponse(res, headers=_NO_STORE)


@router.get("/hub")
async def hub_root_redirect(request: Request) -> RedirectResponse:
    base = _base_path(request)
    query = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(url=f"{base}/api/plugins/{PLUGIN_ID}/hub/{query}", status_code=302)


@router.api_route(
    "/hub/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
)
async def hub_http_proxy(request: Request, path: str = "") -> Response:
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        _enforce_same_origin(request)

    if _PATH_CONTROL_RE.search(path):
        return JSONResponse({"error": "Invalid path."}, status_code=400, headers=_NO_STORE)

    manager = get_manager()
    st = await asyncio.to_thread(manager.status)
    if not st.get("running"):
        return JSONResponse(
            {"error": "agy --hub is not running; start it first."},
            status_code=503,
            headers=_NO_STORE,
        )

    port = int(st["port"])
    base = _base_path(request)
    proxy_prefix = f"{base}/api/plugins/{PLUGIN_ID}/hub"
    raw_upstream_path = "/" + path.lstrip("/") if path else "/"
    safe_upstream_path = quote(raw_upstream_path, safe="/:@!$&'()*+,;=-._~")
    query = f"?{request.url.query}" if request.url.query else ""
    upstream_url = f"http://127.0.0.1:{port}{safe_upstream_path}{query}"

    headers = sanitize_request_headers(request.headers.items(), port)
    body: bytes | None = None
    if request.method not in ("GET", "HEAD"):
        body = await _read_bounded_request_body(request, _MAX_REQUEST_BODY_BYTES)
        if body is None:
            return JSONResponse({"error": "Request body too large."}, status_code=413, headers=_NO_STORE)

    client = _get_http_client()
    try:
        req = client.build_request(
            method=request.method,
            url=upstream_url,
            headers=headers,
            content=body,
        )
        upstream_resp = await client.send(req, stream=True)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        _log.warning("agy --hub upstream HTTP error: %s", exc)
        return JSONResponse(
            {"error": "Upstream hub request failed."},
            status_code=502,
            headers=_NO_STORE,
        )

    try:
        out_headers = sanitize_response_headers(upstream_resp.headers.multi_items(), keep_content_length=True)

        safe_host = _safe_host(request.headers.get("host") or request.url.netloc)
        scheme = request.url.scheme if request.url.scheme in {"http", "https"} else "http"

        loc = out_headers.get("location")
        if loc:
            origin = f"{scheme}://{safe_host}" if safe_host else None
            rewritten_loc = rewrite_upstream_location(loc, port)
            rewritten_loc = rewrite_proxy_location(rewritten_loc, proxy_prefix, origin)
            if rewritten_loc is not None:
                out_headers["location"] = rewritten_loc

        frame_origins = ["'self'"]
        if safe_host:
            frame_origins.append(f"{scheme}://{safe_host}")
        _apply_security_headers(out_headers, frame_origins)

        raw_ct = out_headers.get("content-type") or ""
        media_type = raw_ct.split(";", 1)[0].strip().lower()

        if media_type == "text/html":
            raw_bytes = await _read_bounded_upstream_body(upstream_resp, _MAX_REWRITE_BODY_BYTES)
            await upstream_resp.aclose()
            if raw_bytes is None:
                return JSONResponse({"error": "Upstream HTML response too large."}, status_code=502, headers=_NO_STORE)
            out_headers.pop("content-length", None)
            out_headers.pop("content-encoding", None)
            html = raw_bytes.decode("utf-8", errors="replace")
            if len(html) > _OFFLOAD_REWRITE_THRESHOLD:
                rewritten = await asyncio.to_thread(
                    rewrite_proxy_html,
                    html,
                    proxy_prefix,
                    out_headers.get("content-security-policy"),
                    plugin_id=PLUGIN_ID,
                    base_path=base,
                    replace_history_in_iframe=True,
                )
            else:
                rewritten = rewrite_proxy_html(
                    html,
                    proxy_prefix,
                    out_headers.get("content-security-policy"),
                    plugin_id=PLUGIN_ID,
                    base_path=base,
                    replace_history_in_iframe=True,
                )
            return Response(
                content=rewritten,
                status_code=upstream_resp.status_code,
                headers=out_headers,
            )

        if media_type == "text/css":
            raw_bytes = await _read_bounded_upstream_body(upstream_resp, _MAX_REWRITE_BODY_BYTES)
            await upstream_resp.aclose()
            if raw_bytes is None:
                return JSONResponse({"error": "Upstream CSS response too large."}, status_code=502, headers=_NO_STORE)
            out_headers.pop("content-length", None)
            out_headers.pop("content-encoding", None)
            css = raw_bytes.decode("utf-8", errors="replace")
            if len(css) > _OFFLOAD_REWRITE_THRESHOLD:
                rewritten_css = await asyncio.to_thread(rewrite_proxy_css, css, proxy_prefix)
            else:
                rewritten_css = rewrite_proxy_css(css, proxy_prefix)
            return Response(
                content=rewritten_css,
                status_code=upstream_resp.status_code,
                headers=out_headers,
            )

        async def _stream_body():
            try:
                async for chunk in upstream_resp.aiter_bytes():
                    yield chunk
            finally:
                await upstream_resp.aclose()

        return StreamingResponse(
            _stream_body(),
            status_code=upstream_resp.status_code,
            headers=out_headers,
            background=BackgroundTask(upstream_resp.aclose),
        )
    except BaseException:
        await upstream_resp.aclose()
        raise


def _filter_ws_subprotocols(ws: WebSocket) -> list[str]:
    raw_list = list(ws.scope.get("subprotocols") or [])
    if not raw_list:
        hdr = ws.headers.get("sec-websocket-protocol", "")
        raw_list = [part.strip() for part in hdr.split(",") if part.strip()]
    out: list[str] = []
    for raw in raw_list:
        proto = raw.strip()
        if not proto:
            continue
        low = proto.lower()
        if low == "hermes-plugin-v1" or low.startswith("hermes-plugin-ticket."):
            continue
        out.append(proto)
    return out


async def _proxy_ws(ws: WebSocket, path: str = "") -> None:
    host = ws.headers.get("host") or ws.url.netloc
    if not _validate_origin(ws.headers, host):
        await ws.close(code=1008, reason="Cross-origin WebSocket rejected")
        return

    if _PATH_CONTROL_RE.search(path):
        await ws.close(code=1008, reason="Invalid WebSocket path")
        return

    manager = get_manager()
    st = await asyncio.to_thread(manager.status)
    if not st.get("running"):
        await ws.close(code=1011, reason="agy --hub is not running")
        return

    port = int(st["port"])
    raw_upstream_path = "/" + path.lstrip("/") if path else "/"
    safe_upstream_path = quote(raw_upstream_path, safe="/:@!$&'()*+,;=-._~")
    query = f"?{ws.url.query}" if ws.url.query else ""
    upstream_url = f"ws://localhost:{port}{safe_upstream_path}{query}"

    subprotocols = _filter_ws_subprotocols(ws)

    try:
        async with ws_connect(
            upstream_url,
            host="127.0.0.1",
            port=port,
            origin=websockets.Origin(f"http://localhost:{port}"),
            subprotocols=[websockets.Subprotocol(p) for p in subprotocols] if subprotocols else None,
            max_size=_MAX_WS_MESSAGE_BYTES,
        ) as upstream_ws:
            if upstream_ws.subprotocol:
                await ws.accept(subprotocol=str(upstream_ws.subprotocol))
            else:
                await ws.accept()

            async def _client_to_upstream() -> None:
                while True:
                    msg: Message = await ws.receive()
                    msg_type = msg.get("type")
                    if msg_type == "websocket.disconnect":
                        code = int(msg.get("code") or 1000)
                        await upstream_ws.close(code=code)
                        return
                    if msg.get("text") is not None:
                        await upstream_ws.send(msg["text"])
                    elif msg.get("bytes") is not None:
                        await upstream_ws.send(msg["bytes"])

            async def _upstream_to_client() -> None:
                try:
                    async for payload in upstream_ws:
                        if isinstance(payload, str):
                            await ws.send_text(payload)
                        else:
                            await ws.send_bytes(payload)
                except ConnectionClosed as exc:
                    try:
                        close_code = exc.rcvd.code if exc.rcvd else 1000
                        close_reason = exc.rcvd.reason if exc.rcvd else ""
                        await ws.close(code=close_code, reason=close_reason)
                    except Exception:
                        pass

            t_c2u = asyncio.create_task(_client_to_upstream())
            t_u2c = asyncio.create_task(_upstream_to_client())
            done, pending = await asyncio.wait({t_c2u, t_u2c}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                exc = task.exception()
                if exc and not isinstance(exc, (WebSocketDisconnect, ConnectionClosed, asyncio.CancelledError)):
                    _log.debug("hermes-antigravity-bridge ws relay task ended with error: %s", exc)
    except Exception as exc:
        _log.debug("hermes-antigravity-bridge ws connect/relay failed: %s", exc)
        try:
            await ws.close(code=1011, reason="upstream error")
        except Exception:
            pass


@router.websocket("/hub")
async def hub_ws_root(ws: WebSocket) -> None:
    await _proxy_ws(ws, "")


@router.websocket("/hub/{path:path}")
async def hub_ws_path(ws: WebSocket, path: str = "") -> None:
    await _proxy_ws(ws, path)
