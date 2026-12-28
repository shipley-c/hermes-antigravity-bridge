"""HTTP/WebSocket header sanitization and HTML/CSS/CSP proxy rewriting for local `agy --hub`."""

from __future__ import annotations

import html as html_lib
import json
import re
from typing import Iterable, Mapping
from urllib.parse import urlparse, urlunparse

_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)

_STRIPPED_REQUEST_HEADERS = frozenset(
    {
        "cookie",
        "authorization",
        "host",
        "origin",
        "content-length",
        "accept-encoding",
        "forwarded",
        "x-real-ip",
        "true-client-ip",
        "cf-connecting-ip",
        "cf-ray",
        "cf-ipcountry",
        "cf-visitor",
    }
) | _HOP_BY_HOP_HEADERS

_STRIPPED_RESPONSE_HEADERS = frozenset(
    {
        "x-frame-options",
        "set-cookie",
        "content-length",
        "content-encoding",
    }
) | _HOP_BY_HOP_HEADERS

_NONCE_VALUE_RE = re.compile(r"'nonce-([A-Za-z0-9+/=_-]+)'")
_FRAME_ANCESTORS_RE = re.compile(r"^frame-ancestors(?:\s|$)", re.IGNORECASE)
_HTML_ATTR_RE = re.compile(r"""\b(href|src|action)=(["'])(/[^"']*)\2""", re.IGNORECASE)
# Linear-time patterns (no cross-marker scanning) to avoid quadratic ReDoS.
_CSS_URL_RE = re.compile(r"""url\(\s*(["']?)(/[^)"'(\s]*)\1\s*\)""", re.IGNORECASE)
_HEAD_TAG_RE = re.compile(r"<head(?:\s[^<>]*)?>", re.IGNORECASE)
_SCRIPT_TAG_RE = re.compile(r"<script\b", re.IGNORECASE)
_SCRIPT_NONCE_RE = re.compile(r"""<script\b[^<>]*\snonce=["']([A-Za-z0-9+/=_-]+)["']""", re.IGNORECASE)
_SAFE_ORIGIN_RE = re.compile(r"^https?://(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::\d{1,5})?$")
_UNSAFE_CSS_PREFIX_CHARS = set("\"'();\\\r\n")


def _js_json(value: str) -> str:
    """Serialize a string for safe embedding inside an inline `<script>` tag."""
    return (
        json.dumps(value)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _connection_header_tokens(items: list[tuple[str, str]]) -> set[str]:
    tokens: set[str] = set()
    for k, v in items:
        if k.lower() == "connection" and v:
            for part in v.split(","):
                tok = part.strip().lower()
                if tok:
                    tokens.add(tok)
    return tokens


def _is_stripped_request_header(name: str, extra_hop_by_hop: set[str] | None = None) -> bool:
    lower = name.lower()
    if lower in _STRIPPED_REQUEST_HEADERS:
        return True
    if extra_hop_by_hop and lower in extra_hop_by_hop:
        return True
    return (
        lower.startswith("cf-access-")
        or lower.startswith("x-hermes-")
        or lower.startswith("x-forwarded-")
    )


def sanitize_request_headers(
    raw_headers: Mapping[str, str] | Iterable[tuple[str, str]],
    target_port: int,
    *,
    strip_accept_encoding: bool = True,
) -> dict[str, str]:
    """Strip external auth/proxy headers and rewrite `Host`/`Origin` to localhost:<target_port>."""
    items = list(raw_headers.items() if isinstance(raw_headers, Mapping) else raw_headers)
    extra_hop = _connection_header_tokens(items)
    out: dict[str, str] = {}
    for k, v in items:
        if v is None:
            continue
        lk = k.lower()
        if _is_stripped_request_header(lk, extra_hop):
            if lk == "accept-encoding" and not strip_accept_encoding:
                out[lk] = v
            continue
        if lk == "referer":
            try:
                parsed = urlparse(v)
                out[lk] = urlunparse(
                    ("http", f"localhost:{target_port}", parsed.path or "/", "", parsed.query, "")
                )
            except ValueError:
                continue
            continue
        out[lk] = v
    out["host"] = f"localhost:{target_port}"
    out["origin"] = f"http://localhost:{target_port}"
    return out


def sanitize_response_headers(
    raw_headers: Mapping[str, str] | Iterable[tuple[str, str]],
    *,
    keep_content_length: bool = False,
) -> dict[str, str]:
    """Drop hop-by-hop, Set-Cookie, and frame-blocking headers from an upstream response."""
    items = list(raw_headers.items() if isinstance(raw_headers, Mapping) else raw_headers)
    extra_hop = _connection_header_tokens(items)
    out: dict[str, str] = {}
    csp_parts: list[str] = []
    for k, v in items:
        lk = k.lower()
        if lk in _STRIPPED_RESPONSE_HEADERS or lk in extra_hop:
            if keep_content_length and lk == "content-length":
                out[lk] = v
            continue
        if lk == "content-security-policy":
            if v and v.strip():
                csp_parts.append(v.strip())
            continue
        out[lk] = v
    if csp_parts:
        out["content-security-policy"] = ", ".join(csp_parts)
    return out


def rewrite_upstream_location(location: str | None, target_port: int) -> str | None:
    """Rewrite upstream `http://localhost:<port>/...` redirects to root-relative paths."""
    if not location:
        return location
    try:
        parsed = urlparse(location)
    except ValueError:
        return location
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme == "http" and host in {"localhost", "127.0.0.1"} and parsed.port == target_port:
        path = "/" + (parsed.path or "").lstrip("/\\")
        return urlunparse(("", "", path, parsed.params, parsed.query, parsed.fragment))
    return location


def should_prefix_pathname(
    pathname: str,
    prefix: str,
    *,
    exempt_hermes_apis: bool = True,
) -> bool:
    if not pathname.startswith("/") or pathname.startswith("//") or pathname.startswith("/\\"):
        return False
    if pathname == prefix or pathname.startswith(f"{prefix}/"):
        return False
    if exempt_hermes_apis and (
        pathname.startswith("/api/plugins/") or pathname.startswith("/api/webapp/")
    ):
        return False
    return True


def rewrite_proxy_location(location: str | None, prefix: str, origin: str | None = None) -> str | None:
    """Rewrite root-relative or same-origin `Location` headers so redirects stay inside `prefix`."""
    if not location:
        return location
    if location.startswith("/"):
        return (
            f"{prefix}{location}"
            if should_prefix_pathname(location, prefix, exempt_hermes_apis=False)
            else location
        )
    if origin:
        try:
            u = urlparse(location)
            loc_origin = f"{u.scheme}://{u.netloc}" if u.scheme and u.netloc else ""
            if loc_origin == origin and should_prefix_pathname(u.path or "/", prefix, exempt_hermes_apis=False):
                new_path = f"{prefix}{u.path or '/'}"
                return urlunparse((u.scheme, u.netloc, new_path, u.params, u.query, u.fragment))
        except ValueError:
            return location
    return location


def _valid_frame_origin(token: str) -> bool:
    t = token.strip()
    if t.lower() == "'self'":
        return True
    return bool(_SAFE_ORIGIN_RE.match(t))


def append_frame_ancestors(
    csp_header: str | None,
    origins: str | Iterable[str],
    *,
    insert_if_missing: bool = False,
) -> str | None:
    """Append validated framing origin(s) to every `frame-ancestors` directive, removing `'none'`."""
    if not csp_header:
        return csp_header
    origin_list = [origins] if isinstance(origins, str) else list(origins)
    targets = [o.strip() for o in origin_list if o and o.strip() and _valid_frame_origin(o)]
    if not targets:
        return csp_header

    policies = csp_header.split(",")
    changed = False
    next_policies: list[str] = []
    for policy in policies:
        directives = policy.split(";")
        next_directives: list[str] = []
        saw_frame_ancestors = False
        for raw in directives:
            trimmed = raw.strip()
            if not _FRAME_ANCESTORS_RE.match(trimmed):
                next_directives.append(raw)
                continue
            saw_frame_ancestors = True
            tokens = trimmed.split()
            existing = tokens[1:]
            filtered = [t for t in existing if t.lower() != "'none'"]
            had_none = len(filtered) != len(existing)
            missing = [t for t in targets if all(e.lower() != t.lower() for e in filtered)]
            if not had_none and not missing:
                next_directives.append(raw)
                continue
            changed = True
            leading_len = len(raw) - len(raw.lstrip())
            leading = raw[:leading_len]
            next_tokens = [*filtered, *missing]
            next_directives.append(f"{leading}{tokens[0]} {' '.join(next_tokens)}")
        if insert_if_missing and not saw_frame_ancestors and policy.strip():
            changed = True
            sep = "" if policy.rstrip().endswith(";") else "; "
            next_policies.append(f"{policy.rstrip()}{sep}frame-ancestors {' '.join(targets)}")
        else:
            next_policies.append(";".join(next_directives))
    return ",".join(next_policies) if changed else csp_header


def _extract_csp_nonce(csp_header: str | None) -> str | None:
    if not csp_header:
        return None
    for policy in csp_header.split(","):
        script_src_elem: str | None = None
        script_src: str | None = None
        default_src: str | None = None
        for raw_directive in policy.split(";"):
            directive = raw_directive.strip()
            if not directive:
                continue
            parts = directive.split(None, 1)
            if len(parts) < 2:
                continue
            name, value = parts[0].lower(), parts[1]
            if name == "script-src-elem" and script_src_elem is None:
                script_src_elem = value
            elif name == "script-src" and script_src is None:
                script_src = value
            elif name == "default-src" and default_src is None:
                default_src = value
        effective = (
            script_src_elem
            if script_src_elem is not None
            else (script_src if script_src is not None else default_src)
        )
        if not effective:
            continue
        match = _NONCE_VALUE_RE.search(effective)
        if match:
            return match.group(1)
    return None


def build_proxy_shim_script(
    prefix: str,
    *,
    plugin_id: str = "hermes-antigravity-bridge",
    base_path: str = "",
    replace_history_in_iframe: bool = True,
) -> str:
    """Build the inline runtime shim injected into proxied `agy --hub` HTML documents.

    Rewrites root-relative / same-origin fetch, XHR, Request, EventSource, Worker, Audio,
    sendBeacon, DOM attributes, and WebSocket URLs to stay inside *prefix*, strips the
    prefix via `history.replaceState` inside iframes for React Router, and negotiates
    Hermes Webapp's single-use `hermes-plugin-ticket.*` subprotocol on hub WebSockets.
    """
    prefix_json = _js_json(prefix)
    plugin_json = _js_json(plugin_id)
    base_json = _js_json(base_path)
    history_block = (
        'try{if(window.self!==window.top&&window.history&&typeof window.history.replaceState==="function"){'
        'const lp=window.location.pathname||"";'
        'if(lp===P||lp.startsWith(P+"/")){'
        'let st=lp.slice(P.length)||"/";if(st[0]!=="/")st="/"+st;'
        'window.history.replaceState(window.history.state,"",st+(window.location.search||"")+(window.location.hash||""));'
        "}}}"
        "catch{}"
        if replace_history_in_iframe
        else ""
    )
    return (
        "(()=>{"
        "if(window.__hermesAgyBridgeShim)return;"
        f"const P={prefix_json},PLG={plugin_json},BASE={base_json};"
        "window.__hermesAgyBridgeShim=P;"
        'const skip=(p)=>p===P||p.startsWith(P+"/")||p.startsWith("/api/plugins/")||p.startsWith("/api/webapp/");'
        'const stripTicketProtos=(arr)=>arr.filter((p)=>{const s=String(p).trim().toLowerCase();return s!=="hermes-plugin-v1"&&!s.startsWith("hermes-plugin-ticket.");});'
        'const rw=(raw)=>{'
        "if(raw==null)return raw;"
        'if(typeof URL==="function"&&raw instanceof URL)return rw(raw.href);'
        "const s=String(raw);"
        'if(!s||s[0]==="#"||/^(?:data|blob|mailto|javascript):/i.test(s))return raw;'
        'if(s[0]==="/"&&s[1]!=="/"&&s[1]!=="\\\\"){'
        'try{const u=new URL(s,window.location.origin);return skip(u.pathname)?s:P+s;}catch{return skip(s)?s:P+s;}}'
        'if(/^(?:https?|wss?):/i.test(s)){'
        "try{const u=new URL(s);if(u.host===window.location.host&&u.pathname[0]===\"/\"&&!skip(u.pathname)){u.pathname=P+u.pathname;return u.toString();}}catch{}"
        "return raw;}"
        'if(!s.startsWith("//")&&!/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(s)){'
        "try{const u=new URL(s,window.location.href);if(u.host===window.location.host&&u.pathname[0]===\"/\"&&!skip(u.pathname)){return P+u.pathname+u.search+u.hash;}}catch{}}"
        "return raw;};"
        'const OrigReq=window.Request;'
        'if(typeof OrigReq==="function"){'
        'const PatchedReq=function(input,init){if(typeof input==="string"||(typeof URL==="function"&&input instanceof URL)){return new OrigReq(rw(input),init);}return new OrigReq(input,init);};'
        "PatchedReq.prototype=OrigReq.prototype;Object.setPrototypeOf(PatchedReq,OrigReq);window.Request=PatchedReq;}"
        'const origFetch=window.fetch;'
        'if(typeof origFetch==="function"){'
        'window.fetch=function(input,init){'
        'if(typeof input==="string"||(typeof URL==="function"&&input instanceof URL)){return origFetch.call(this,rw(input),init);}'
        'if(input&&typeof input==="object"&&typeof input.url==="string"){const nu=rw(input.url);if(nu!==input.url&&typeof OrigReq==="function"){return origFetch.call(this,new OrigReq(nu,input),init);}}'
        "return origFetch.call(this,input,init);};}"
        'if(window.XMLHttpRequest&&window.XMLHttpRequest.prototype){'
        "const origOpen=window.XMLHttpRequest.prototype.open;"
        "window.XMLHttpRequest.prototype.open=function(method,url,...rest){return origOpen.call(this,method,rw(url),...rest);};}"
        'const OrigWS=window.WebSocket;'
        'if(typeof OrigWS==="function"){'
        'const isHubWs=(uStr)=>{try{const u=new URL(uStr,window.location.href);return u.host===window.location.host&&(u.pathname===P||u.pathname.startsWith(P+"/"));}catch{return false;}};'
        'const getSessionHeader=()=>{try{const k="hermes.webapp.session.v1:"+JSON.stringify([window.location.origin,BASE]);const t=window.sessionStorage.getItem(k);return t?{"X-Hermes-Session-Token":t}:{};}catch{return{};}};'
        'const mintTicket=async(signal)=>{const r=await origFetch(BASE+"/api/webapp/socket-ticket?socket=plugin&plugin="+encodeURIComponent(PLG),{method:"POST",credentials:"same-origin",headers:getSessionHeader(),signal});if(r.status===404||r.status===405)return null;if(!r.ok)throw new Error("ticket_"+r.status);const d=await r.json();return typeof d?.ticket==="string"&&d.ticket.trim()?d.ticket.trim():null;};'
        'const MAX_Q=128;'
        'const PatchedWS=function(url,protocols){'
        "const target=rw(url);"
        'const origProtos=protocols===undefined?[]:(Array.isArray(protocols)?protocols.slice():[String(protocols)]);'
        'const cleanProtos=stripTicketProtos(origProtos);'
        'if(!isHubWs(target))return cleanProtos.length?new OrigWS(target,cleanProtos):new OrigWS(target);'
        "const facade=new EventTarget();"
        "let inner=null,state=OrigWS.CONNECTING,closedEarly=false,closeReq=null,bType='blob';"
        "const q=[];const ac=typeof AbortController==='function'?new AbortController():null;"
        'const handlers={open:null,message:null,error:null,close:null};'
        'const emit=(type,ev)=>{const h=handlers[type];if(typeof h==="function"){try{h.call(facade,ev);}catch{}}facade.dispatchEvent(ev);};'
        'const failClose=(reason)=>{q.length=0;if(state===OrigWS.CLOSED)return;state=OrigWS.CLOSED;emit("error",new Event("error"));emit("close",new CloseEvent("close",{code:1006,reason:reason||"",wasClean:false}));};'
        'Object.defineProperties(facade,{'
        'url:{get:()=>inner?inner.url:String(target)},'
        'readyState:{get:()=>inner?inner.readyState:state},'
        'bufferedAmount:{get:()=>inner?inner.bufferedAmount:0},'
        'extensions:{get:()=>inner?inner.extensions:""},'
        'protocol:{get:()=>inner?inner.protocol:""},'
        'binaryType:{get:()=>inner?inner.binaryType:bType,set:(v)=>{bType=v;if(inner)inner.binaryType=v;}},'
        'onopen:{get:()=>handlers.open,set:(v)=>{handlers.open=v;}},'
        'onmessage:{get:()=>handlers.message,set:(v)=>{handlers.message=v;}},'
        'onerror:{get:()=>handlers.error,set:(v)=>{handlers.error=v;}},'
        'onclose:{get:()=>handlers.close,set:(v)=>{handlers.close=v;}}'
        "});"
        'facade.send=(data)=>{if(inner&&inner.readyState===OrigWS.OPEN){inner.send(data);return;}if(state===OrigWS.CLOSED||state===OrigWS.CLOSING)throw new DOMException("WebSocket is not open","InvalidStateError");if(q.length>=MAX_Q)throw new DOMException("WebSocket send queue full","QuotaExceededError");q.push(data);};'
        'facade.close=(code,reason)=>{q.length=0;if(inner){inner.close(code,reason);return;}closedEarly=true;closeReq=[code,reason];state=OrigWS.CLOSING;if(ac)try{ac.abort();}catch{}};'
        '(async()=>{try{'
        "const ticket=await mintTicket(ac?ac.signal:undefined);"
        "if(closedEarly){q.length=0;state=OrigWS.CLOSED;emit(\"close\",new CloseEvent(\"close\",{code:closeReq?.[0]||1000,reason:closeReq?.[1]||\"\",wasClean:true}));return;}"
        'const protos=ticket?[...cleanProtos,"hermes-plugin-v1","hermes-plugin-ticket."+ticket]:cleanProtos;'
        "inner=protos.length?new OrigWS(target,protos):new OrigWS(target);"
        "inner.binaryType=bType;"
        'inner.onopen=(ev)=>{state=inner.readyState;let i=0;while(i<q.length&&inner.readyState===OrigWS.OPEN){try{inner.send(q[i]);}catch{}i++;}q.length=0;emit("open",ev);};'
        'inner.onmessage=(ev)=>emit("message",new MessageEvent("message",{data:ev.data,origin:ev.origin,lastEventId:ev.lastEventId,source:ev.source,ports:ev.ports}));'
        'inner.onerror=(ev)=>emit("error",new Event("error"));'
        'inner.onclose=(ev)=>{q.length=0;state=OrigWS.CLOSED;emit("close",new CloseEvent("close",{code:ev.code,reason:ev.reason,wasClean:ev.wasClean}));};'
        '}catch(e){if(closedEarly){q.length=0;state=OrigWS.CLOSED;emit("close",new CloseEvent("close",{code:closeReq?.[0]||1000,reason:closeReq?.[1]||"",wasClean:true}));return;}failClose(e&&e.message?e.message:"ticket_failed");}})();'
        "return facade;};"
        "PatchedWS.prototype=OrigWS.prototype;"
        'for(const k of ["CONNECTING","OPEN","CLOSING","CLOSED"]){if(k in OrigWS)PatchedWS[k]=OrigWS[k];}'
        "window.WebSocket=PatchedWS;}"
        'const OrigES=window.EventSource;'
        'if(typeof OrigES==="function"){const PatchedES=function(url,init){return init===undefined?new OrigES(rw(url)):new OrigES(rw(url),init);};PatchedES.prototype=OrigES.prototype;window.EventSource=PatchedES;}'
        'for(const name of ["Worker","SharedWorker"]){const OrigW=window[name];if(typeof OrigW==="function"){const PatchedW=function(url,opts){return opts===undefined?new OrigW(rw(url)):new OrigW(rw(url),opts);};PatchedW.prototype=OrigW.prototype;window[name]=PatchedW;}}'
        'const OrigAudio=window.Audio;'
        'if(typeof OrigAudio==="function"){const PatchedAudio=function(src){return src===undefined?new OrigAudio():new OrigAudio(rw(src));};PatchedAudio.prototype=OrigAudio.prototype;window.Audio=PatchedAudio;}'
        'if(window.navigator&&typeof window.navigator.sendBeacon==="function"){const origBeacon=window.navigator.sendBeacon.bind(window.navigator);window.navigator.sendBeacon=(url,data)=>origBeacon(rw(url),data);}'
        'const TAGS=new Set(["SCRIPT","LINK","IMG","AUDIO","VIDEO","SOURCE","IFRAME","FORM"]);'
        'if(window.Element&&window.Element.prototype){'
        "const origSetAttr=window.Element.prototype.setAttribute;"
        'window.Element.prototype.setAttribute=function(name,value){const ln=String(name).toLowerCase();if((ln==="src"||ln==="href"||ln==="action")&&TAGS.has(this.tagName)){return origSetAttr.call(this,name,rw(value));}return origSetAttr.call(this,name,value);};}'
        'const patchProp=(ctor,prop)=>{if(!ctor||!ctor.prototype)return;const desc=Object.getOwnPropertyDescriptor(ctor.prototype,prop);if(desc&&typeof desc.set==="function"){Object.defineProperty(ctor.prototype,prop,{configurable:true,enumerable:desc.enumerable,get:desc.get,set(v){return desc.set.call(this,rw(v));}});}};'
        'patchProp(window.HTMLScriptElement,"src");patchProp(window.HTMLLinkElement,"href");patchProp(window.HTMLImageElement,"src");patchProp(window.HTMLMediaElement,"src");'
        f"{history_block}"
        "})();"
    )


def _find_head_inner_html(html: str) -> str | None:
    m = _HEAD_TAG_RE.search(html)
    if not m:
        return None
    end_idx = html.lower().find("</head>", m.end())
    if end_idx == -1:
        return None
    return html[m.end() : end_idx]


def rewrite_proxy_html(
    html: str,
    prefix: str,
    csp_header: str | None = None,
    *,
    plugin_id: str = "hermes-antigravity-bridge",
    base_path: str = "",
    replace_history_in_iframe: bool = True,
) -> str:
    """Rewrite root-relative HTML asset attributes and inject the proxy shim in `<head>`."""
    nonce = _extract_csp_nonce(csp_header)
    if not nonce:
        head_inner = _find_head_inner_html(html)
        scope = head_inner if head_inner is not None else html
        nonce_match = _SCRIPT_NONCE_RE.search(scope)
        nonce = nonce_match.group(1) if nonce_match else None

    safe_prefix = html_lib.escape(prefix, quote=True)

    def _attr_sub(m: re.Match[str]) -> str:
        attr, quote, val = m.group(1), m.group(2), m.group(3)
        if not should_prefix_pathname(val, prefix):
            return m.group(0)
        return f"{attr}={quote}{safe_prefix}{val}{quote}"

    rewritten = _HTML_ATTR_RE.sub(_attr_sub, html)
    nonce_attr = f' nonce="{html_lib.escape(nonce, quote=True)}"' if nonce else ""
    shim = build_proxy_shim_script(
        prefix,
        plugin_id=plugin_id,
        base_path=base_path,
        replace_history_in_iframe=replace_history_in_iframe,
    )
    tag = f"<script{nonce_attr}>{shim}</script>"
    if _HEAD_TAG_RE.search(rewritten):
        return _HEAD_TAG_RE.sub(lambda m: f"{m.group(0)}{tag}", rewritten, count=1)
    if _SCRIPT_TAG_RE.search(rewritten):
        return _SCRIPT_TAG_RE.sub(lambda m: f"{tag}{m.group(0)}", rewritten, count=1)
    return f"{tag}{rewritten}"


def rewrite_proxy_css(css: str, prefix: str) -> str:
    """Rewrite root-relative CSS `url(/...)` references to stay inside `prefix`."""
    if any(ch in _UNSAFE_CSS_PREFIX_CHARS for ch in prefix):
        return css

    def _css_sub(m: re.Match[str]) -> str:
        quote, val = m.group(1), m.group(2)
        if not should_prefix_pathname(val, prefix):
            return m.group(0)
        return f"url({quote}{prefix}{val}{quote})"

    return _CSS_URL_RE.sub(_css_sub, css)
