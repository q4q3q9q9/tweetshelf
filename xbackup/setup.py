"""First-run setup: X developer credentials entered in the web page, checks with plain-language
hints for the usual configuration mistakes, and explanations for X's error answers.

Credentials come from (later wins): the KEYS file, data/secrets/app_keys.json (written by the
web page), environment variables X_CLIENT_ID / X_CLIENT_SECRET / X_BEARER_TOKEN."""
from __future__ import annotations

import base64
import binascii
import json
import os
from urllib.parse import urlparse

import httpx

from .db import get_meta
from .log import kv, log

FIELDS = ("client_id", "client_secret", "bearer_token")
ENV = {"client_id": "X_CLIENT_ID", "client_secret": "X_CLIENT_SECRET", "bearer_token": "X_BEARER_TOKEN"}
REQUIRED_SCOPES = {"tweet.read", "users.read", "bookmark.read", "follows.read", "like.read", "offline.access"}


def granted_scopes(cfg) -> set[str]:
    return set((_tokens(cfg).get("scope") or "").split())


def missing_scopes(cfg) -> set[str]:
    """Scopes the stored authorization lacks (empty when unknown: older token files)."""
    g = granted_scopes(cfg)
    return REQUIRED_SCOPES - g if g else set()
API = "https://api.x.com"


# ------------------------------------------------------------------ storage
def app_keys_path(cfg):
    return cfg.secrets_dir / "app_keys.json"


def load_app_keys(secrets_dir) -> dict:
    p = secrets_dir / "app_keys.json"
    try:
        d = json.loads(p.read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return {k: v for k, v in d.items() if k in FIELDS and isinstance(v, str) and v}


def sources(cfg) -> dict:
    """Where each credential currently comes from: env | web | keys_file | None."""
    web = load_app_keys(cfg.secrets_dir)
    out = {}
    for k in FIELDS:
        if os.environ.get(ENV[k]):
            out[k] = "env"
        elif web.get(k):
            out[k] = "web"
        elif cfg.keys.get(k):
            out[k] = "keys_file"
        else:
            out[k] = None
    return out


def save_keys(cfg, values: dict) -> dict:
    """Store the credentials typed into the page (blank = keep the saved one; values coming from
    environment variables cannot be changed here) and apply them to the running process."""
    cfg.secrets_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(cfg.secrets_dir, 0o700)
    cur = load_app_keys(cfg.secrets_dir)
    changed = []
    for k in FIELDS:
        v = (values.get(k) or "").strip()
        if not v or os.environ.get(ENV[k]):
            continue
        if cur.get(k) != v:
            cur[k] = v
            changed.append(k)
    p = app_keys_path(cfg)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, indent=1))
    os.chmod(tmp, 0o600)
    tmp.replace(p)
    for k in changed:
        cfg.keys[k] = cur[k]
    log.info(kv("setup.keys_saved", fields=changed))       # names only, never values
    return {"changed": changed, "warnings": lint(cfg.keys)}


def mask(v: str | None) -> str | None:
    if not v:
        return None
    return v[:4] + "…" + v[-4:] if len(v) > 12 else "…"


# ------------------------------------------------------------------ offline checks
def _client_id_kind(v: str) -> str:
    """OAuth 2.0 Client IDs are base64 of '<id>:1:ci'. API Keys (OAuth 1.0a consumer keys) are
    ~25 plain characters: the most common mix-up."""
    try:
        raw = base64.b64decode(v + "=" * (-len(v) % 4), validate=False).decode("ascii", "ignore")
    except (binascii.Error, ValueError):
        raw = ""
    if raw.endswith(":ci"):
        return "client_id"
    if v.startswith("AAAAAAAAAAAAAAAAAAAA"):
        return "bearer"
    if len(v) <= 30 and v.isalnum():
        return "api_key"
    return "unknown"


def lint(keys: dict) -> list[dict]:
    """Mistakes that can be seen without asking X. Each: {field, level (error|warn), msg}."""
    out = []
    cid, sec, bt = keys.get("client_id") or "", keys.get("client_secret") or "", keys.get("bearer_token") or ""
    if not cid:
        out.append({"field": "client_id", "level": "error", "msg": "还没填 Client ID。"})
    else:
        kind = _client_id_kind(cid)
        if kind == "api_key":
            out.append({"field": "client_id", "level": "error", "msg":
                        "这看起来是「API Key（Consumer Key）」，不是 OAuth 2.0 的 Client ID。"
                        "Client ID 在开发者后台 App 的「Keys and tokens」页，OAuth 2.0 那一栏。"})
        elif kind == "bearer":
            out.append({"field": "client_id", "level": "error", "msg": "这里填成了 Bearer Token。Client ID 一般是三十几位、以 MTpjaQ 结尾。"})
        elif kind == "unknown":
            out.append({"field": "client_id", "level": "warn", "msg": "格式不像常见的 Client ID（通常三十几位、以 MTpjaQ 结尾），请再核对一下。"})
    if not sec:
        out.append({"field": "client_secret", "level": "warn", "msg":
                    "没填 Client Secret。只有 App 类型是「Native App」（公共客户端）时才可以不填；"
                    "按本说明建的「Web App」必须填，否则授权会报 unauthorized_client。"})
    elif sec.startswith("AAAAAAAAAAAAAAAAAAAA"):
        out.append({"field": "client_secret", "level": "error", "msg": "这里填成了 Bearer Token，不是 Client Secret。"})
    elif sec == cid:
        out.append({"field": "client_secret", "level": "error", "msg": "Client Secret 和 Client ID 填成一样的了。"})
    if not bt:
        out.append({"field": "bearer_token", "level": "warn", "msg":
                    "没填 Bearer Token：查不到余额，设了「余额下限」时程序会为了安全暂停所有付费请求。"})
    elif not bt.startswith("AAAAAAAAAAAAAAAAAAAA"):
        out.append({"field": "bearer_token", "level": "warn", "msg":
                    "Bearer Token 通常以一长串 AAAA 开头。如果填的是 Access Token 或 API Secret，查余额会失败。"})
    for k, v in (("client_id", cid), ("client_secret", sec), ("bearer_token", bt)):
        if v and (v != v.strip() or " " in v or "\n" in v):
            out.append({"field": k, "level": "error", "msg": "值里有空格或换行，复制时多带了字符。"})
        if v and v.startswith(("'", '"')):
            out.append({"field": k, "level": "error", "msg": "值带了引号，去掉引号。"})
    return out


def lint_redirect(uri: str) -> list[dict]:
    out = []
    u = urlparse(uri or "")
    if u.scheme not in ("http", "https") or not u.netloc:
        out.append({"field": "redirect_uri", "level": "error", "msg": "回调地址要是完整网址，例如 http://127.0.0.1:8765/callback。"})
        return out
    if u.hostname == "localhost":
        out.append({"field": "redirect_uri", "level": "warn", "msg":
                    "X 的后台常常不接受 localhost，换成 127.0.0.1（后台登记的也要一起改）。"})
    if uri.endswith("/") and u.path not in ("", "/"):
        out.append({"field": "redirect_uri", "level": "warn", "msg": "末尾多了一个 /。后台登记的地址必须一字不差，包括有没有末尾斜杠。"})
    return out


# ------------------------------------------------------------------ X error explanations
def explain(status: int, body: str = "", where: str = "api") -> str | None:
    """A plain-language cause + fix for an error answer from X, or None if not recognised."""
    b = (body or "").lower()
    if where == "token":
        if "redirect" in b and ("match" in b or "uri" in b):
            return "回调地址和开发者后台登记的不一致。到 App →「User authentication settings」→「Callback URI」，填成和本页一模一样的地址（http/https、端口、末尾斜杠都要一致）。"
        if "authorization code" in b or ("invalid" in b and "code" in b):
            return "授权码已过期或已经用过（X 的授权码只有大约 30 秒有效）。重新点「打开 X 授权页」，同意后马上把地址粘回来。"
        if status == 401 or "unauthorized_client" in b or "missing valid authorization" in b:
            return ("Client ID / Client Secret 不对，或 App 类型不匹配。检查：① 两个值来自同一个 App 的「OAuth 2.0 Client ID and Client Secret」；"
                    "② 重新生成过 Secret 就要填新的；③ App 类型选「Web App, Automated App or Bot」时必须填 Secret，选「Native App」时不要填。")
        if "invalid_client" in b:
            return "Client ID 不存在或不属于 OAuth 2.0。确认填的是「OAuth 2.0 Client ID」，不是 API Key。"
    if where == "refresh":
        if status in (400, 401) and ("invalid" in b or "token" in b):
            return "长期凭据（refresh token）已失效：重新生成过 Client Secret、在 X 上撤销了授权，或很久没用。到「连接 X」页重新授权一次即可，存档不受影响。"
    if status == 402 or "creditsdepleted" in b or "credits" in b and "depleted" in b:
        return "开发者账户没有余额（credits）。到 console.x.com →「Billing / Credits」充值后再试。"
    if status == 403 and ("client-not-enrolled" in b or "not-enrolled" in b or "attached to a project" in b):
        return ("这个 App 还不能调用 API（client-not-enrolled）。常见原因：开发者账户还没充值 / 没开通按量付费，"
                "或者 App 没有关联到账户下的项目（Project）。到 console.x.com 检查 Billing 和 App 所在的位置。")
    if status == 403 and ("oauth1" in b or "oauth 1" in b or "unsupported authentication" in b):
        return "用错了凭据类型：这个接口要用 OAuth 2.0 用户授权。重新在「连接 X」页授权。"
    if status == 403 and "scope" in b:
        return "授权时缺少需要的权限（scope）。到「连接 X」页重新授权，并确认 X 授权页列出了「书签」「关注」等权限。"
    if status == 401 and where == "bearer":
        return "Bearer Token 无效：可能填错了，或者在后台重新生成过（旧的会立即失效）。到 App →「Keys and tokens」→「Bearer Token」重新生成并填入。"
    if status == 401:
        return "身份验证失败。程序会自动续期；如果反复出现，到「连接 X」页重新授权。"
    if status == 429:
        return "请求太频繁，被 X 限流。程序会自动等待后重试，一般不用处理。"
    if status >= 500:
        return "X 服务端暂时出错，稍后会自动重试。"
    return None


# ------------------------------------------------------------------ live checks
def check(cfg, conn, http: httpx.Client | None = None) -> list[dict]:
    """Ordered checklist for the setup page. Each item: {id, title, ok (True/False/None),
    detail, fix}. Only free requests are made (balance); nothing billed."""
    items = []
    src = sources(cfg)
    problems = lint(cfg.keys)
    errs = [p for p in problems if p["level"] == "error"]
    items.append({"id": "keys", "title": "开发者凭据",
                  "ok": not errs and bool(cfg.keys.get("client_id")),
                  "detail": "；".join(p["msg"] for p in problems) or "Client ID / Secret / Bearer Token 格式看起来没问题。",
                  "fix": None, "sources": src})

    redirect = cfg.raw.get("auth", {}).get("redirect_uri", "")
    rl = lint_redirect(redirect)
    items.append({"id": "redirect", "title": "回调地址",
                  "ok": not any(p["level"] == "error" for p in rl),
                  "detail": f"本程序使用：{redirect}。" + "".join(p["msg"] for p in rl),
                  "fix": "开发者后台 App →「User authentication settings」→「Callback URI / Redirect URL」必须登记完全相同的地址。"})

    bt = cfg.keys.get("bearer_token")
    if not bt:
        items.append({"id": "bearer", "title": "余额查询（Bearer Token）", "ok": None,
                      "detail": "没填，跳过。", "fix": "建议填上：有它才能显示余额、在余额不足时自动停下。"})
    else:
        own = http is None
        http = http or httpx.Client(proxy=cfg.proxy, timeout=20)
        try:
            r = http.get(f"{API}/2/usage/credits", headers={"Authorization": f"Bearer {bt}"})
            if r.status_code == 200:
                bal = float((r.json().get("data") or {}).get("total_balance", 0))
                items.append({"id": "bearer", "title": "余额查询（Bearer Token）", "ok": bal > 0,
                              "detail": f"连接正常，当前余额 ${bal:.2f}。",
                              "fix": None if bal > 0 else explain(402)})
            else:
                items.append({"id": "bearer", "title": "余额查询（Bearer Token）", "ok": False,
                              "detail": f"X 返回 HTTP {r.status_code}。",
                              "fix": explain(r.status_code, r.text, "bearer") or r.text[:200]})
        except httpx.HTTPError as e:
            items.append({"id": "bearer", "title": "余额查询（Bearer Token）", "ok": False,
                          "detail": f"连不上 api.x.com（{type(e).__name__}）。",
                          "fix": "检查网络；所在网络访问不了 X 的话，在 config.yaml 里设置 proxy，或用环境变量 XB_PROXY。"})
        finally:
            if own:
                http.close()

    tok = _tokens(cfg)
    user = get_meta(conn, "my_username")
    terr = get_meta(conn, "token_error")
    if not (tok.get("access_token") or tok.get("refresh_token")):
        items.append({"id": "auth", "title": "授权你的 X 账号", "ok": False, "detail": "还没有授权。",
                      "fix": "前面几项没问题后，点下面的「打开 X 授权页」。"})
    else:
        scope = set((tok.get("scope") or "").split())
        missing = REQUIRED_SCOPES - scope if scope else set()
        ok = not terr and not missing
        detail = (f"已授权 @{user}。" if user else "已授权。") + (f" 最近一次续期失败：{terr}" if terr else "")
        fix = None
        if missing:
            fix = f"授权缺少权限：{', '.join(sorted(missing))}。重新授权一次；如果仍然缺，检查 App 的身份验证设置里 OAuth 2.0 已打开并保存。"
        elif terr:
            fix = explain(401, terr, "refresh")
        items.append({"id": "auth", "title": "授权你的 X 账号", "ok": ok, "detail": detail, "fix": fix})

    n = conn.execute("SELECT COUNT(*) FROM x_folders WHERE removed_at IS NULL").fetchone()[0]
    st = conn.execute("SELECT last_run_at FROM sync_state WHERE job_key='folders_list'").fetchone()
    items.append({"id": "folders", "title": "书签文件夹", "ok": True if n else None,
                  "detail": f"已从 X 读到 {n} 个文件夹。" if n else
                  ("读过了，但你的账号没有书签文件夹（文件夹是 X Premium 功能）。可以改用「同步全部书签」。" if st else "还没读取。"),
                  "fix": None if n or st else "授权完成后点「读取文件夹列表」（免费）。"})
    return items


def _tokens(cfg) -> dict:
    try:
        return json.loads((cfg.secrets_dir / "tokens.json").read_text())
    except (FileNotFoundError, ValueError):
        return {}


def connected(cfg) -> bool:
    t = _tokens(cfg)
    return bool(cfg.keys.get("client_id") and (t.get("access_token") or t.get("refresh_token")))
