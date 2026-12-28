"""B 站扫码登录：生成登录二维码 → 轮询扫码状态 → 成功后拿到 Cookie 并保存到本机凭证文件。

流程（与 B 站网页端登录完全一致，官方 passport 接口）：
  1. GET  https://passport.bilibili.com/x/passport-login/web/qrcode/generate   拿到 qrcode_key 与登录 URL；
  2. 前端把登录 URL 渲染成二维码，用户用 B 站手机 App 扫码并在手机上确认；
  3. GET  https://passport.bilibili.com/x/passport-login/web/qrcode/poll?qrcode_key=...  轮询：
       86101 未扫码 / 86090 已扫码待确认 / 86038 二维码已失效 / 0 登录成功（Set-Cookie 下发 SESSDATA 等）；
  4. 登录成功后把 Cookie 整串写入 data/bili_cookie.json（仅本机、0600 权限），采集时自动读取。

安全边界：Cookie 只在服务端保存与使用，永远不回传给前端；接口只返回登录状态与脱敏摘要。
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

import httpx

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
NAV_URL = "https://api.bilibili.com/x/web-interface/nav"

COOKIE_FILENAME = "bili_cookie.json"

# 轮询返回的 data.code
WAITING_SCAN = 86101
WAITING_CONFIRM = 86090
EXPIRED = 86038
SUCCESS = 0

_login_lock = Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def cookie_path(data_dir) -> Path:
    return Path(data_dir) / COOKIE_FILENAME


def load_saved_cookie(data_dir) -> dict | None:
    """读取本机保存的登录 Cookie 文件；不存在或损坏返回 None。"""
    path = cookie_path(data_dir)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) and data.get("cookie") else None


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def save_cookie(data_dir, cookie: str, extra: dict | None = None) -> dict:
    """保存 Cookie 整串（0600 权限）。返回脱敏摘要。"""
    record = {"cookie": cookie, "saved_at": _now(), **(extra or {})}
    _write_private(cookie_path(data_dir), json.dumps(record, ensure_ascii=False, indent=1))
    return public_summary(record)


def clear_cookie(data_dir) -> bool:
    path = cookie_path(data_dir)
    if path.exists():
        path.unlink()
        return True
    return False


def public_summary(record: dict | None) -> dict:
    """给前端/接口看的脱敏摘要：绝不包含 Cookie 值。"""
    if not record or not record.get("cookie"):
        return {"logged_in": False}
    cookie = record["cookie"]
    names = [part.split("=", 1)[0].strip() for part in cookie.split(";") if "=" in part]
    return {
        "logged_in": bool(record.get("cookie")),
        "uname": record.get("uname") or "",
        "mid": record.get("mid") or "",
        "saved_at": record.get("saved_at") or "",
        "cookie_names": names[:12],
        "has_sessdata": "SESSDATA" in names,
    }


def _client() -> httpx.Client:
    return httpx.Client(headers={"User-Agent": UA, "Referer": "https://www.bilibili.com/", "Origin": "https://www.bilibili.com"}, timeout=15.0, follow_redirects=False)


def generate_qr() -> dict:
    """申请一张登录二维码。返回 {qrcode_key, url, expires_in}。"""
    with _client() as c:
        r = c.get(GENERATE_URL)
        r.raise_for_status()
        body = r.json()
    if body.get("code") != 0:
        raise RuntimeError(f"B 站登录接口返回异常：code={body.get('code')} {body.get('message', '')}")
    data = body.get("data") or {}
    if not data.get("qrcode_key") or not data.get("url"):
        raise RuntimeError("B 站登录接口未返回二维码")
    return {"qrcode_key": data["qrcode_key"], "url": data["url"], "expires_in": 180}


def poll_qr(qrcode_key: str, data_dir) -> dict:
    """查询一次扫码状态；登录成功时保存 Cookie 并返回脱敏摘要。

    返回 {"status": "waiting_scan"|"waiting_confirm"|"expired"|"success"|"error", ...}
    """
    if not qrcode_key:
        return {"status": "error", "message": "缺少 qrcode_key"}
    with _client() as c:
        r = c.get(POLL_URL, params={"qrcode_key": qrcode_key})
        try:
            body = r.json()
        except Exception:
            return {"status": "error", "message": f"登录接口返回异常（HTTP {r.status_code}）"}
        if body.get("code") != 0:
            return {"status": "error", "message": str(body.get("message") or "登录接口异常")[:120]}
        data = body.get("data") or {}
        code = data.get("code")
        if code == WAITING_SCAN:
            return {"status": "waiting_scan", "message": "等待扫码"}
        if code == WAITING_CONFIRM:
            return {"status": "waiting_confirm", "message": "已扫码，请在手机上确认登录"}
        if code == EXPIRED:
            return {"status": "expired", "message": "二维码已过期，请刷新"}
        if code != SUCCESS:
            return {"status": "error", "message": str(data.get("message") or f"未知状态 {code}")[:120]}

        # 登录成功：Cookie 在本次响应的 Set-Cookie 里（SESSDATA / bili_jct / DedeUserID 等）
        pairs: dict[str, str] = {}
        headers = r.headers
        raw_list = headers.get_list("set-cookie") if hasattr(headers, "get_list") else [headers.get("set-cookie", "")]
        for raw in raw_list:
            if not raw:
                continue
            first = raw.split(";", 1)[0]
            if "=" in first:
                k, v = first.split("=", 1)
                pairs[k.strip()] = v.strip()
        # 有些环境下 httpx 会解析到 client.cookies；两者合并
        for k, v in c.cookies.items():
            pairs.setdefault(k, v)
        if "SESSDATA" not in pairs:
            return {"status": "error", "message": "登录成功但未拿到 SESSDATA，请重试或检查网络环境"}
        # 按 B 站网页端习惯的顺序拼整串
        order = ["SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid", "buvid3", "buvid4", "b_nut"]
        names = [n for n in order if n in pairs] + [n for n in pairs if n not in order]
        cookie_str = "; ".join(f"{n}={pairs[n]}" for n in names)

        uname, mid = "", ""
        try:
            nav = c.get(NAV_URL, headers={"Cookie": cookie_str})
            nb = nav.json()
            if nb.get("code") == 0 and (nb.get("data") or {}).get("isLogin"):
                uname = (nb["data"].get("uname") or "")[:40]
                mid = str(nb["data"].get("mid") or "")
        except Exception:
            pass  # 昵称拿不到不影响登录态本身

        with _login_lock:
            summary = save_cookie(data_dir, cookie_str, {"uname": uname, "mid": mid, "source": "qr_login"})
        return {"status": "success", "message": "登录成功，Cookie 已保存到本机", **summary}


def verify_login(cookie: str) -> dict:
    """用 nav 接口验证 Cookie 是否仍然有效（不返回任何 Cookie 值）。"""
    if not cookie:
        return {"valid": False}
    try:
        with httpx.Client(headers={"User-Agent": UA, "Referer": "https://www.bilibili.com/", "Cookie": cookie}, timeout=10.0) as c:
            b = c.get(NAV_URL).json()
        d = b.get("data") or {}
        if b.get("code") == 0 and d.get("isLogin"):
            return {"valid": True, "uname": d.get("uname") or "", "mid": str(d.get("mid") or "")}
        return {"valid": False, "code": b.get("code")}
    except Exception:
        return {"valid": False}
