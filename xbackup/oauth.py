"""Re-authorize the X account from the web UI (OAuth 2.0 authorization code + PKCE).

The NAS is never exposed, so the callback is not received by a server: X redirects the
browser to the registered redirect URI (e.g. http://127.0.0.1:8765/callback), which may not
even load, and the user pastes that address back into the page."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from .db import get_meta, set_meta
from .log import kv, log
from .xapi import TOKEN_URL, TokenStore

AUTHORIZE_URL = "https://x.com/i/oauth2/authorize"
SCOPES = "tweet.read users.read bookmark.read follows.read like.read offline.access"
PENDING_TTL = 15 * 60


def start(cfg, conn) -> str:
    from .setup import lint
    cid = cfg.keys.get("client_id")
    bad = [p["msg"] for p in lint(cfg.keys) if p["level"] == "error" and p["field"] in ("client_id", "client_secret")]
    if bad:
        raise ValueError("先修正开发者凭据：" + " ".join(bad))
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    redirect = cfg.raw.get("auth", {}).get("redirect_uri", "http://127.0.0.1:8765/callback")
    set_meta(conn, "oauth_pending", json.dumps({"state": state, "verifier": verifier,
                                                "redirect": redirect, "at": time.time()}))
    log.info(kv("oauth.start", redirect=redirect))
    return AUTHORIZE_URL + "?" + urlencode({
        "response_type": "code", "client_id": cid, "redirect_uri": redirect, "scope": SCOPES,
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})


def parse_callback(pasted: str) -> tuple[str, str]:
    """-> (code, state) from the pasted redirect address."""
    q = parse_qs(urlparse(pasted.strip()).query)
    if "error" in q:
        e = q["error"][0]
        if e == "access_denied":
            raise ValueError("你在 X 授权页点了取消（access_denied）。重新打开授权页并点「Authorize app」。")
        raise ValueError(f"X 返回了错误：{e}" + (f"（{q['error_description'][0]}）" if q.get("error_description") else ""))
    if not q.get("code") or not q.get("state"):
        raise ValueError("这个地址里没有 code / state，请粘贴授权后浏览器地址栏里的完整地址")
    return q["code"][0], q["state"][0]


def finish(cfg, conn, pasted: str) -> dict:
    pend = json.loads(get_meta(conn, "oauth_pending") or "{}")
    if not pend or time.time() - pend.get("at", 0) > PENDING_TTL:
        raise ValueError("授权已过期，请重新点「重新授权 X」")
    code, state = parse_callback(pasted)
    if state != pend["state"]:
        raise ValueError("state 对不上：请使用这次授权跳转后的地址")
    cid, secret = cfg.keys.get("client_id"), cfg.keys.get("client_secret")
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": pend["redirect"],
            "code_verifier": pend["verifier"]}
    if not secret:
        data["client_id"] = cid
    with httpx.Client(proxy=cfg.proxy, timeout=30) as http:
        r = http.post(TOKEN_URL, data=data, auth=(cid, secret) if secret else None)
        if r.status_code != 200:
            from .setup import explain
            log.error(kv("oauth.exchange_failed", status=r.status_code, body=r.text[:300]))
            hint = explain(r.status_code, r.text, "token")
            raise ValueError(f"换取 token 失败（HTTP {r.status_code}）：{r.text[:200]}" + (f"\n怎么办：{hint}" if hint else ""))
        tok = r.json()
        me = http.get("https://api.x.com/2/users/me", headers={"Authorization": f"Bearer {tok['access_token']}"})
    if me.status_code != 200 or not (me.json().get("data") or {}).get("id"):
        from .setup import explain
        log.error(kv("oauth.identity_failed", status=me.status_code))
        hint = explain(me.status_code, me.text)
        raise ValueError(f"授权成功了，但确认账号身份失败（HTTP {me.status_code}），为安全起见没有保存。"
                         + (hint or "请稍后重试"))
    from .setup import REQUIRED_SCOPES
    granted = set((tok.get("scope") or "").split())
    missing = REQUIRED_SCOPES - granted if granted else set()
    if missing:
        raise ValueError(f"授权缺少权限：{', '.join(sorted(missing))}，没有保存。"
                         "检查 App 的身份验证设置里 OAuth 2.0 已打开并保存，然后重新授权。")
    who = me.json()["data"]
    expected = get_meta(conn, "my_user_id")
    if expected and who["id"] != expected:
        raise ValueError(f"授权的是 @{who.get('username')}，不是这个存档的账号；没有保存")
    store = TokenStore(cfg)
    with store.lock():
        store.reload()
        store.replace_tokens(tok, "reauth")
    set_meta(conn, "oauth_pending", None)
    set_meta(conn, "token_error", None)
    if not expected:
        set_meta(conn, "my_user_id", who["id"])
        set_meta(conn, "my_username", who.get("username"))
    log.info(kv("oauth.done", user_id=who["id"], scope=tok.get("scope")))
    return {"ok": True, "username": who.get("username"), "scope": tok.get("scope")}
