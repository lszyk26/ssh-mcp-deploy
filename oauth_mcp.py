# -*- coding: utf-8 -*-
"""mcp_oauth: 给 MCP 服务加装 OAuth 2.1 授权服务器（纯标准库）

支持：
  GET  /.well-known/oauth-protected-resource   RFC9728 资源元数据
  GET  /.well-known/oauth-authorization-server 授权服务器元数据
  POST /register                               动态客户端注册 (RFC7591)
  GET  /authorize                              授权页（输入 key）
  POST /authorize                              校验 key 后发授权码
  POST /token                                  授权码/刷新令牌换 token (PKCE)
静态方式同时保留：Authorization: Bearer <MCP_TOKEN>
"""
import base64
import hashlib
import html
import json
import os
import secrets
import threading
import time
from urllib.parse import urlparse, parse_qs, urlencode

STORE = os.environ.get("MCP_OAUTH_STORE", "/opt/ssh-mcp/oauth_state.json")
SCOPE = "mcp"
ACCESS_TTL = 60 * 60 * 24 * 30      # 30 天
CODE_TTL = 300                       # 5 分钟
_LOCK = threading.Lock()


def _empty():
    return {"clients": {}, "codes": {}, "tokens": {}, "refresh": {}}


def _load():
    try:
        with open(STORE, "r", encoding="utf-8") as f:
            d = json.load(f)
            for k in _empty():
                d.setdefault(k, {})
            return d
    except Exception:
        return _empty()


def _save(d):
    try:
        os.makedirs(os.path.dirname(STORE), exist_ok=True)
        tmp = STORE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f)
        os.replace(tmp, STORE)
        os.chmod(STORE, 0o600)
    except Exception:
        pass


def _gc(d):
    now = time.time()
    for bucket, ttl in (("codes", CODE_TTL), ("tokens", ACCESS_TTL), ("refresh", ACCESS_TTL * 2)):
        for k in list(d.get(bucket, {})):
            ent = d[bucket][k]
            if not isinstance(ent, dict):
                d[bucket].pop(k, None)
                continue
            if float(ent.get("exp", 0)) < now:
                d[bucket].pop(k, None)


def public_base(handler):
    """推导对外基址：优先 X-Forwarded-*，其次 Host"""
    h = handler.headers
    host = (h.get("X-Forwarded-Host") or h.get("Host") or "").strip()
    proto = (h.get("X-Forwarded-Proto") or "").strip().lower()
    if not proto:
        proto = "https" if (handler.headers.get("X-Forwarded-Ssl") or True) else "http"
    if not host:
        host = "localhost"
    return proto + "://" + host


def _current_key(handler, supplied):
    """校验用户输入的 key 是否为服务主 token"""
    if not supplied:
        return False
    tok = os.environ.get("SSHMCP_TOKEN", "") or ""
    prev = os.environ.get("SSHMCP_TOKEN_PREV", "") or ""
    supplied = supplied.strip()
    return bool(supplied) and (supplied == tok or (prev and supplied == prev))


def check_token(key):
    """校验此前通过 OAuth 签发的 access_token"""
    if not key:
        return False
    key = key.strip()
    if not key:
        return False
    d = _load()
    ent = d.get("tokens", {}).get(key)
    if not ent:
        return False
    if float(ent.get("exp", 0)) < time.time():
        return False
    return True


# ---------- HTTP helpers ----------
def _json(handler, code, obj, extra_headers=None):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Cache-Control", "no-store")
    for k, v in (extra_headers or {}).items():
        handler.send_header(k, v)
    handler.end_headers()
    try:
        handler.wfile.write(body)
    except Exception:
        pass


def _redirect(handler, url):
    handler.send_response(302)
    handler.send_header("Location", url)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", "0")
    handler.end_headers()


def _s256(verifier):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


LOGIN_PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>授权连接 · {svc}</title>
<style>
:root{{--bg:#0f172a;--card:#ffffff;--ink:#18232d;--dim:#5c6873;--acc:#e9693b}}
*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:radial-gradient(1200px 600px at 20% -10%,#1e293b,transparent),var(--bg);
font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,"PingFang SC","Microsoft YaHei",sans-serif;
color:var(--ink);padding:24px}}
.card{{width:100%;max-width:400px;background:var(--card);border-radius:16px;padding:28px 24px 22px;
box-shadow:0 24px 60px rgba(0,0,0,.45);animation:in .45s cubic-bezier(.2,.8,.2,1) both}}
@keyframes in{{from{{opacity:0;transform:translateY(14px) scale(.985)}}to{{opacity:1;transform:none}}}}
h1{{font-size:17px;margin:0 0 4px}}
p.sub{{margin:0 0 20px;color:var(--dim);font-size:13px}}
label{{display:block;font-size:12px;color:var(--dim);margin:0 0 6px}}
input{{width:100%;padding:12px 14px;border:1px solid #d5d9de;border-radius:10px;font-size:15px;
outline:none;transition:border-color .2s,box-shadow .2s}}
input:focus{{border-color:var(--acc);box-shadow:0 0 0 3px rgba(233,105,59,.15)}}
button{{width:100%;margin-top:16px;padding:12px;border:0;border-radius:10px;background:var(--acc);
color:#fff;font-size:15px;font-weight:600;cursor:pointer;transition:transform .12s,filter .2s}}
button:hover{{filter:brightness(1.06)}}
button:active{{transform:scale(.985)}}
.foot{{margin-top:16px;font-size:12px;color:var(--dim);word-break:break-all}}
.err{{margin:12px 0 0;padding:10px 12px;border-radius:10px;background:#fdecea;color:#b3261e;font-size:13px;
animation:shake .3s}}
@keyframes shake{{0%,100%{{transform:translateX(0)}}25%{{transform:translateX(-4px)}}75%{{transform:translateX(4px)}}}}
</style></head>
<body><form class="card" method="post" action="{action}">
<h1>授权 {svc}</h1>
<p class="sub">{client} 请求访问此 MCP 服务，请输入访问密钥。</p>
<label for="k">访问密钥</label>
<input id="k" name="key" type="password" autocomplete="current-password" autofocus placeholder="输入 key">
{hidden}
{err}
<button type="submit">授权并继续</button>
<div class="foot">重定向到：{redirect_uri}</div>
</form></body></html>"""


def _login_html(base, svc, client_name, params, err=""):
    action = base + "/authorize"
    hidden = "".join(
        '<input type="hidden" name="%s" value="%s">' % (html.escape(k), html.escape(v))
        for k, v in params.items()
    )
    return LOGIN_PAGE.format(
        svc=html.escape(svc), client=html.escape(client_name or "客户端"),
        action=html.escape(action), hidden=hidden,
        err=('<p class="err">%s</p>' % html.escape(err)) if err else "",
        redirect_uri=html.escape(params.get("redirect_uri", "")),
    )


def _meta(base):
    return {
        "issuer": base,
        "authorization_endpoint": base + "/authorize",
        "token_endpoint": base + "/token",
        "registration_endpoint": base + "/register",
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
        "code_challenge_methods_supported": ["S256", "plain"],
        "scopes_supported": [SCOPE],
        "service_documentation": base + "/health",
    }


def handle(handler, body=None, raw=None):
    """主入口：返回 True 表示请求已被本模块处理"""
    try:
        path = urlparse(handler.path).path.rstrip("/") or "/"
        method = handler.command.upper()
        # 默认不对外广播 OAuth 能力：部分 MCP 客户端一旦发现 /.well-known 有授权元数据，
        # 就会优先走「授权」流程，表现为「URL 里已经带了 token 还要我授权」。
        # 需要恢复时把 SSHMCP_OAUTH_ADVERTISE=1 写进 systemd 环境并重启即可。
        if path.startswith("/.well-known/") and os.environ.get("SSHMCP_OAUTH_ADVERTISE") != "1":
            return False
        base = public_base(handler)
        svc = os.environ.get("MCP_OAUTH_SVC") or "ssh-mcp"

        # ---- 资源元数据（RFC9728） ----
        if path in ("/.well-known/oauth-protected-resource",
                    "/.well-known/oauth-protected-resource/mcp",
                    "/.well-known/oauth-protected-resource/ssh-mcp"):
            _json(handler, 200, {
                "resource": base + "/mcp",
                "authorization_servers": [base],
                "bearer_methods_supported": ["header"],
                "scopes_supported": [SCOPE],
            })
            return True

        # ---- 授权服务器元数据 ----
        if path in ("/.well-known/oauth-authorization-server",
                    "/.well-known/oauth-authorization-server/mcp",
                    "/.well-known/openid-configuration"):
            _json(handler, 200, _meta(base))
            return True

        # ---- 动态客户端注册 ----
        if path == "/register" and method == "POST":
            b = body if isinstance(body, dict) else {}
            cid = "mcp_" + secrets.token_urlsafe(18)
            d = _load()
            d.setdefault("clients", {})[cid] = {
                "client_id": cid,
                "client_name": b.get("client_name") or "mcp-client",
                "redirect_uris": b.get("redirect_uris") or [],
                "created": time.time(),
            }
            _save(d)
            _json(handler, 200, {
                "client_id": cid,
                "client_id_issued_at": int(time.time()),
                "client_name": d["clients"][cid]["client_name"],
                "redirect_uris": d["clients"][cid]["redirect_uris"],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            })
            return True

        # ---- 授权端点 ----
        if path == "/authorize":
            q = parse_qs(urlparse(handler.path).query)
            if method == "POST":
                form = parse_qs((raw or b"").decode("utf-8", "ignore")) if raw else {}
                for k, v in form.items():
                    q[k] = v
            def g(name, default=""):
                return (q.get(name) or [default])[0]
            cid = g("client_id")
            redirect_uri = g("redirect_uri")
            challenge = g("code_challenge")
            cmethod = (g("code_challenge_method") or "plain").upper()
            state = g("state")
            scope = g("scope") or SCOPE
            rtype = g("response_type") or "code"
            supplied = (q.get("key") or [""])[0]

            if rtype != "code":
                _json(handler, 400, {"error": "unsupported_response_type"})
                return True
            if not redirect_uri:
                _json(handler, 400, {"error": "invalid_request", "error_description": "缺少 redirect_uri"})
                return True

            params = {"client_id": cid, "redirect_uri": redirect_uri,
                      "response_type": "code", "scope": scope}
            for k, v in (("state", state), ("code_challenge", challenge),
                         ("code_challenge_method", cmethod), ("resource", g("resource"))):
                if v:
                    params[k] = v

            if not _current_key(handler, supplied):
                if supplied:
                    d = _load()
                    cname = (d.get("clients", {}).get(cid, {}) or {}).get("client_name", "")
                    page = _login_html(base, svc, cname, params, err="密钥不正确，请重试")
                    _html(handler, 200, page)
                    return True
                d = _load()
                cname = (d.get("clients", {}).get(cid, {}) or {}).get("client_name", "")
                _html(handler, 200, _login_html(base, svc, cname, params))
                return True

            code = secrets.token_urlsafe(32)
            d = _load()
            _gc(d)
            d.setdefault("codes", {})[code] = {
                "client_id": cid, "redirect_uri": redirect_uri,
                "challenge": challenge, "method": cmethod,
                "scope": scope, "exp": time.time() + CODE_TTL,
            }
            _save(d)
            sep = "&" if urlparse(redirect_uri).query else "?"
            loc = redirect_uri + sep + urlencode({"code": code, **({"state": state} if state else {})})
            _redirect(handler, loc)
            return True

        # ---- 令牌端点 ----
        if path == "/token" and method == "POST":
            form = parse_qs((raw or b"").decode("utf-8", "ignore")) if raw else {}
            b = body if isinstance(body, dict) else {}
            def f(name):
                v = form.get(name) or ([b.get(name)] if b.get(name) else [""])
                return (v or [""])[0]
            grant = f("grant_type")
            d = _load()
            _gc(d)
            if grant == "refresh_token":
                rt = f("refresh_token")
                ent = d.get("refresh", {}).get(rt)
                if not ent:
                    _json(handler, 400, {"error": "invalid_grant"})
                    return True
                at = secrets.token_urlsafe(32)
                d.setdefault("tokens", {})[at] = {"exp": time.time() + ACCESS_TTL,
                                                  "client_id": ent.get("client_id"), "scope": SCOPE}
                _save(d)
                _json(handler, 200, {"access_token": at, "token_type": "Bearer",
                                     "expires_in": ACCESS_TTL, "refresh_token": rt,
                                     "scope": SCOPE})
                return True
            if grant != "authorization_code":
                _json(handler, 400, {"error": "unsupported_grant_type"})
                return True
            code = f("code")
            verifier = f("code_verifier")
            ent = d.get("codes", {}).get(code)
            if not ent:
                _json(handler, 400, {"error": "invalid_grant", "error_description": "授权码无效或已使用"})
                return True
            if float(ent.get("exp", 0)) < time.time():
                d["codes"].pop(code, None)
                _save(d)
                _json(handler, 400, {"error": "invalid_grant", "error_description": "授权码已过期"})
                return True
            ch = ent.get("challenge") or ""
            if ch:
                if not verifier:
                    _json(handler, 400, {"error": "invalid_request", "error_description": "缺少 code_verifier"})
                    return True
                calc = _s256(verifier) if ent.get("method") == "S256" else verifier
                if calc != ch:
                    _json(handler, 400, {"error": "invalid_grant", "error_description": "PKCE 校验失败"})
                    return True
            d["codes"].pop(code, None)
            at = secrets.token_urlsafe(32)
            rt = secrets.token_urlsafe(32)
            d.setdefault("tokens", {})[at] = {"exp": time.time() + ACCESS_TTL,
                                              "client_id": ent.get("client_id"), "scope": SCOPE}
            d.setdefault("refresh", {})[rt] = {"exp": time.time() + ACCESS_TTL * 2,
                                               "client_id": ent.get("client_id")}
            _save(d)
            _json(handler, 200, {"access_token": at, "token_type": "Bearer",
                                 "expires_in": ACCESS_TTL, "refresh_token": rt, "scope": SCOPE})
            return True

        return False
    except Exception as e:
        try:
            _json(handler, 500, {"error": "oauth_internal", "error_description": str(e)})
        except Exception:
            pass
        return True


def _html(handler, code, page):
    body = page.encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Frame-Options", "DENY")
    handler.end_headers()
    try:
        handler.wfile.write(body)
    except Exception:
        pass
