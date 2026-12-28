"""Tests for HTTP/WS header sanitization and HTML/CSS/CSP proxy rewriting."""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hermes_antigravity_bridge.proxy_rewrite import (
    _CSS_URL_RE,
    _HEAD_TAG_RE,
    _SCRIPT_NONCE_RE,
    append_frame_ancestors,
    build_proxy_shim_script,
    rewrite_proxy_css,
    rewrite_proxy_html,
    rewrite_proxy_location,
    rewrite_upstream_location,
    sanitize_request_headers,
    sanitize_response_headers,
)


def test_sanitize_request_headers_strips_auth_and_sets_localhost():
    out = sanitize_request_headers(
        {
            "Host": "home.example.com",
            "Origin": "https://home.example.com",
            "Cookie": "hermes_session=secret",
            "Authorization": "Bearer secret",
            "X-Hermes-Session-Token": "tok",
            "CF-Access-Jwt-Assertion": "jwt",
            "Forwarded": "for=1.2.3.4",
            "X-Real-IP": "1.2.3.4",
            "True-Client-IP": "1.2.3.4",
            "X-Forwarded-For": "1.2.3.4",
            "Connection": "keep-alive, x-custom-hop",
            "X-Custom-Hop": "drop-me",
            "Referer": "https://home.example.com/api/plugins/hermes-antigravity-bridge/hub/chat",
            "Accept": "text/html",
        },
        4400,
    )
    assert out["host"] == "localhost:4400"
    assert out["origin"] == "http://localhost:4400"
    assert out["referer"] == "http://localhost:4400/api/plugins/hermes-antigravity-bridge/hub/chat"
    assert out["accept"] == "text/html"
    for forbidden in (
        "cookie",
        "authorization",
        "x-hermes-session-token",
        "cf-access-jwt-assertion",
        "forwarded",
        "x-real-ip",
        "true-client-ip",
        "x-forwarded-for",
        "x-custom-hop",
    ):
        assert forbidden not in out


def test_sanitize_response_headers_strips_set_cookie_and_joins_csp():
    out = sanitize_response_headers(
        [
            ("X-Frame-Options", "DENY"),
            ("Set-Cookie", "sid=1; Path=/"),
            ("Content-Security-Policy", "default-src 'self'"),
            ("Content-Security-Policy", "frame-ancestors 'none'"),
            ("Connection", "x-resp-hop"),
            ("X-Resp-Hop", "drop"),
            ("Content-Type", "text/html"),
        ]
    )
    assert "x-frame-options" not in out
    assert "set-cookie" not in out
    assert "x-resp-hop" not in out
    assert out["content-security-policy"] == "default-src 'self', frame-ancestors 'none'"


def test_rewrite_locations():
    assert rewrite_upstream_location("http://localhost:4400/ready?a=1", 4400) == "/ready?a=1"
    assert rewrite_upstream_location("http://127.0.0.1:4400", 4400) == "/"
    assert rewrite_upstream_location("http://127.0.0.1:4400//evil.com", 4400) == "/evil.com"
    assert rewrite_upstream_location("https://accounts.google.com/auth", 4400) == "https://accounts.google.com/auth"

    prefix = "/api/plugins/hermes-antigravity-bridge/hub"
    assert rewrite_proxy_location("/assets/app.js", prefix, "https://home.example.com") == (
        "/api/plugins/hermes-antigravity-bridge/hub/assets/app.js"
    )
    assert rewrite_proxy_location("/api/plugins/other/x", prefix, "https://home.example.com") == (
        "/api/plugins/hermes-antigravity-bridge/hub/api/plugins/other/x"
    )
    assert rewrite_proxy_location("/api/plugins/hermes-antigravity-bridge/hub/x", prefix, "https://home.example.com") == (
        "/api/plugins/hermes-antigravity-bridge/hub/x"
    )
    assert (
        rewrite_proxy_location("https://home.example.com/chat", prefix, "https://home.example.com")
        == "https://home.example.com/api/plugins/hermes-antigravity-bridge/hub/chat"
    )


def test_append_frame_ancestors_handles_none_multipolicy_injection_and_insert():
    csp = "default-src 'self'; frame-ancestors 'none'; img-src *"
    updated = append_frame_ancestors(csp, ["'self'", "https://home.example.com"])
    assert "'none'" not in updated
    assert "frame-ancestors 'self' https://home.example.com" in updated
    assert append_frame_ancestors(updated, ["'self'", "https://home.example.com"]) == updated

    # Malicious origin with semicolon/space is rejected.
    safe = append_frame_ancestors(
        "frame-ancestors 'none'",
        ["'self'", "https://evil.example; script-src 'unsafe-inline'"],
    )
    assert "unsafe-inline" not in safe
    assert "evil.example" not in safe

    # insert_if_missing adds frame-ancestors when absent.
    inserted = append_frame_ancestors("default-src 'self'", ["'self'"], insert_if_missing=True)
    assert "frame-ancestors 'self'" in inserted

    multi = "frame-ancestors 'none', default-src 'self'; frame-ancestors https://a.example"
    multi_updated = append_frame_ancestors(multi, "https://b.example")
    assert "frame-ancestors https://b.example" in multi_updated
    assert "frame-ancestors https://a.example https://b.example" in multi_updated


def test_rewrite_proxy_html_injects_shim_escapes_script_and_preserves_nonce():
    html = '<!doctype html><html><head><script nonce="abc123">console.log(1)</script><link rel="stylesheet" href="/app.css"></head><body><img src="/logo.png"></body></html>'
    out = rewrite_proxy_html(
        html,
        "/api/plugins/hermes-antigravity-bridge/hub",
        "script-src 'nonce-abc123'; frame-ancestors 'none'",
    )
    assert 'href="/api/plugins/hermes-antigravity-bridge/hub/app.css"' in out
    assert 'src="/api/plugins/hermes-antigravity-bridge/hub/logo.png"' in out
    assert '<head><script nonce="abc123">' in out
    assert "hermes-plugin-ticket." in out
    assert "isHubWs" in out
    assert "history.replaceState" in out

    # script-tag breakout & HTML attr escape in prefix/base_path
    evil_out = rewrite_proxy_html(
        '<head></head><a href="/x">hi</a>',
        '/x</script><script>alert(1)</script>"',
        base_path='/b</script>',
    )
    assert "</script><script>alert(1)" not in evil_out
    assert "\\u003c/script\\u003e" in evil_out
    assert "&quot;" in evil_out

    no_history = build_proxy_shim_script("/api/plugins/hermes-antigravity-bridge/hub", replace_history_in_iframe=False)
    assert "history.replaceState" not in no_history


def test_rewrite_proxy_html_and_css_no_quadratic_redos():
    for label, fn in [
        ("_CSS_URL_RE", lambda: _CSS_URL_RE.search("url(/" * 4000)),
        ("_HEAD_TAG_RE", lambda: _HEAD_TAG_RE.search("<head " * 4000)),
        ("_SCRIPT_NONCE_RE", lambda: _SCRIPT_NONCE_RE.search("<script " * 4000)),
        ("rewrite_proxy_html", lambda: rewrite_proxy_html("<head>" * 4000, "/p")),
        ("rewrite_proxy_css", lambda: rewrite_proxy_css("url(/" * 4000, "/p")),
    ]:
        t0 = time.perf_counter()
        fn()
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.2, f"{label} took {elapsed:.3f}s (possible ReDoS regression)"


def test_rewrite_proxy_css():
    css = "body{background:url(/bg.png);} .icon{src:url('/api/plugins/hermes-antigravity-bridge/hub/a.svg');}"
    out = rewrite_proxy_css(css, "/api/plugins/hermes-antigravity-bridge/hub")
    assert "url(/api/plugins/hermes-antigravity-bridge/hub/bg.png)" in out
    assert "url('/api/plugins/hermes-antigravity-bridge/hub/a.svg')" in out
    # Unsafe prefix chars are refused rather than interpolated.
    assert rewrite_proxy_css("body{background:url(/bg.png);}", '/p");color:red') == "body{background:url(/bg.png);}"
