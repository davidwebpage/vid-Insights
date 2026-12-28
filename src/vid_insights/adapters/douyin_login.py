"""抖音扫码登录：独立线程 + sync_playwright 打开 douyin.com 登录页 → 用户手机扫码 →
捕获登录态存 storage_state（data/douyin_state.json），采集器注入复用。

登录成功判定：cookie 出现 sessionid/ss/sid_guard 任一（游客只有 ttwid/s_v_web_id/odin_tt）。
二维码过期自动检测；180s 超时。线程方式避开 FastAPI sync endpoint 里没有 running loop 的问题。
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

from .douyin_comments import _find_chromium, _UA

_LOGIN_COOKIE_NAMES = {"sessionid", "sessionid_ss", "sid_tt", "sid_guard"}
_QR_POLL_TIMEOUT_S = 180


def is_logged_in(data_dir: Path) -> bool:
    f = data_dir / "douyin_state.json"
    if not f.exists():
        return False
    try:
        state = json.loads(f.read_text())
        names = {c.get("name") for c in state.get("cookies", [])}
        return bool(_LOGIN_COOKIE_NAMES & names)
    except Exception:
        return False


class DouyinLoginSession:
    def __init__(self, session_id: str, data_dir: Path):
        self.session_id = session_id
        self.data_dir = data_dir
        self.state_file = data_dir / "douyin_state.json"
        self.qr_path: Path | None = None
        self.status = "pending"
        self.error: str | None = None
        self._thread: threading.Thread | None = None

    def _run(self) -> None:
        try:
            from playwright.sync_api import sync_playwright

            exe = _find_chromium()
            if exe is None:
                self.status, self.error = "failed", "未找到 Playwright Chromium"
                return
            self._sync_pw = sync_playwright()
            self._pw_mgr = self._sync_pw.start()
            browser = self._pw_mgr.chromium.launch(headless=True, executable_path=exe)
            self._ctx = browser.new_context(user_agent=_UA, viewport={"width": 1000, "height": 800})
            page = self._ctx.new_page()
            # 登录独立页会重定向坏掉；正确路径：主页 → 点顶栏「登录」→ 弹二维码面板
            page.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(7000)
            try:
                page.locator("text='登录'").first.click(timeout=6000)
            except Exception:
                # 元素可能在视口外（顶栏折叠）：JS 强制点击
                page.evaluate(
                    "() => { const els = Array.from(document.querySelectorAll('div, p, a, button, span'));"
                    " const el = els.find(e => e.textContent.trim() === '登录' && e.offsetParent);"
                    " if (el) el.click(); else throw new Error('找不到登录按钮'); }"
                )
            page.wait_for_timeout(5000)
            # 二维码是 canvas 渲染（img 选择器拿不到），截「扫码登录」标题下方 210×210 区域
            panel = page.locator("text='扫码登录'").first
            bbox = panel.bounding_box()
            if not bbox:
                self.status, self.error = "failed", "登录二维码面板未出现"
                browser.close()
                self._pw_mgr.stop()
                return
            self.qr_clip = {"x": bbox["x"] - 90, "y": bbox["y"] + 25, "width": 210, "height": 210}
            self._page = page
            self.qr_path = self.data_dir / f"dy_qr_{self.session_id}.png"
            page.screenshot(path=str(self.qr_path), clip=self.qr_clip)
            deadline = time.time() + _QR_POLL_TIMEOUT_S
            while time.time() < deadline:
                time.sleep(2)
                # 实时重截当前二维码：抖音登录码会自动轮换，缓存旧码扫了即失效
                try:
                    page.screenshot(path=str(self.qr_path), clip=self.qr_clip)
                except Exception:
                    pass
                cookies = {c["name"] for c in self._ctx.cookies()}
                if _LOGIN_COOKIE_NAMES & cookies:
                    self._ctx.storage_state(path=str(self.state_file))
                    self.status = "ok"
                    break
                expired = False
                for t in ("二维码已过期", "已过期", "重新获取"):
                    if page.locator(f"text={t}").count():
                        expired = True
                        break
                if expired:
                    self.status, self.error = "expired", "二维码已过期，请重新发起登录"
                    break
            else:
                self.status, self.error = "expired", f"扫码超时（{_QR_POLL_TIMEOUT_S}s）"
            browser.close()
            self._pw_mgr.stop()
        except Exception as exc:
            self.status, self.error = "failed", str(exc)[:200]

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"dy-login-{self.session_id}")
        self._thread.start()

    def poll(self) -> dict:
        qr_ver = None
        if self.qr_path and Path(self.qr_path).exists():
            qr_ver = int(Path(self.qr_path).stat().st_mtime * 1000)
        return {"session_id": self.session_id, "status": self.status, "error": self.error,
                "qr_path": str(self.qr_path) if self.qr_path else None, "qr_ver": qr_ver}


_active_session: DouyinLoginSession | None = None


def login_begin(data_dir: Path) -> dict:
    global _active_session
    if _active_session and _active_session._thread and _active_session._thread.is_alive():
        st = _active_session.poll()
        if st["status"] == "pending":
            return st
    if is_logged_in(data_dir):
        return {"session_id": "", "status": "ok", "already": True}
    _active_session = DouyinLoginSession(uuid.uuid4().hex[:8], data_dir)
    _active_session.start()
    for _ in range(50):
        if _active_session.qr_path or _active_session.status != "pending":
            break
        time.sleep(0.3)
    return _active_session.poll()


def login_poll(data_dir: Path) -> dict:
    if _active_session is None:
        return {"status": "ok" if is_logged_in(data_dir) else "idle"}
    st = _active_session.poll()
    if st["status"] == "ok":
        st["qr_path"] = None
    return st


def login_logout(data_dir: Path) -> dict:
    global _active_session
    _active_session = None
    f = data_dir / "douyin_state.json"
    if f.exists():
        f.unlink()
    return {"logged_out": True}
