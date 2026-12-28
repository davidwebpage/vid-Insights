"""抖音评论采集器：真实浏览器上下文 + 签名 URL 翻页重放（2026-12-28 实测架构）。

为什么必须走真实浏览器：抖音 /aweme/v1/web/comment/list/ 自 2026-08 起对非真实浏览器
静默空体（HTTP 200 + body 0 字节，即使带 Cookie）。本采集器用 Playwright 打开作品页，
拦截页面自身发出的签名评论请求（含 a_bogus / msToken / verifyFp 等），在页面上下文里
fetch 重放并翻页（cursor 取响应的 cursor 字段），游客态可采 ~73 条样本，登录态更多。

登录态：扫码登录后 storage_state 持久化到 data/douyin_state.json，采集时注入。
楼中楼：comment/list/reply/ 同域可达，对 reply_comment_total>0 的主评逐条抓取。
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from .base import NOT_FOUND, RATE_LIMITED, UPSTREAM_CHANGED, AdapterError

_PLAYWRIGHT_EXE_CANDIDATES = [
    Path.home() / "Library/Caches/ms-playwright/chromium_headless_shell-1248/chrome-headless-shell-mac-arm64/chrome-headless-shell",
    Path.home() / "Library/Caches/ms-playwright/chromium_headless_shell-1249/chrome-headless-shell-mac-arm64/chrome-headless-shell",
]
_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


def _find_chromium() -> str | None:
    for cand in _PLAYWRIGHT_EXE_CANDIDATES:
        if cand.exists():
            return str(cand)
    # 回退：playwright 自管的 chromium
    base = Path.home() / "Library/Caches/ms-playwright"
    if base.exists():
        for d in sorted(base.glob("chromium_headless_shell-*")):
            exe = d / "chrome-headless-shell-mac-arm64/chrome-headless-shell"
            if exe.exists():
                return str(exe)
        for d in sorted(base.glob("chromium-*")):
            exe = d / "chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
            if exe.exists():
                return str(exe)
    return None


class DouyinCommentCollector:
    """抖音评论采集：浏览器上下文 + 签名重放。游客态可用，登录态增益。"""

    def __init__(self, state_file: Path | None = None, max_comments: int = 1000, max_replies_per_comment: int = 20):
        self.state_file = state_file
        self.max_comments = max_comments
        self.max_replies_per_comment = max_replies_per_comment
        self.requests = 0

    async def collect(self, aweme_id: str) -> tuple[list[dict], dict]:
        """返回 (comments, meta)。comments 与 B 站 Comment 模型字段同构。"""
        from playwright.async_api import async_playwright

        exe = _find_chromium()
        if exe is None:
            raise AdapterError(UPSTREAM_CHANGED, "douyin", "未找到 Playwright Chromium（先运行 playwright install chromium）")
        state_path = self.state_file if (self.state_file and Path(self.state_file).exists()) else None
        comments: dict[str, dict] = {}
        meta: dict = {"mode": "guest", "pages": 0, "total_hint": None, "replies": 0}

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, executable_path=exe)
            kwargs: dict = {"user_agent": _UA, "viewport": {"width": 1400, "height": 1000}}
            if state_path:
                kwargs["storage_state"] = str(state_path)
                meta["mode"] = "cookie"
            ctx = await browser.new_context(**kwargs)
            page = await ctx.new_page()

            first_url: str | None = None
            page_total: int | None = None

            async def on_request(req) -> None:
                nonlocal first_url
                if first_url is None and "comment/list" in req.url and "/reply/" not in req.url:
                    first_url = req.url

            page.on("request", on_request)
            try:
                await page.goto(f"https://www.douyin.com/video/{aweme_id}", wait_until="domcontentloaded", timeout=45000)
            except Exception as exc:
                await browser.close()
                raise AdapterError(RATE_LIMITED, "douyin", f"作品页打开失败：{str(exc)[:120]}", retriable=True) from exc
            # 等页面自身的评论签名请求出现
            for _ in range(25):
                if first_url:
                    break
                await page.wait_for_timeout(1000)
            if not first_url:
                for sel in ("text=评论", "[data-e2e=feed-comment-icon]"):
                    try:
                        await page.click(sel, timeout=2000)
                        break
                    except Exception:
                        continue
                for _ in range(10):
                    if first_url:
                        break
                    await page.wait_for_timeout(1000)
            if not first_url:
                await browser.close()
                raise AdapterError(NOT_FOUND, "douyin", "页面未发起评论请求（可能是验证页或作品不可见）")

            # 一级评论翻页：重放签名 URL（页面上下文 fetch，同源带 cookie）
            cursor = 0
            for _ in range(60):
                if len(comments) >= self.max_comments:
                    meta["stop"] = "max_comments"
                    break
                url = re.sub(r"cursor=\d+", f"cursor={cursor}", first_url)
                self.requests += 1
                try:
                    r = await asyncio.wait_for(page.evaluate(
                        """async (u) => {
                            const r = await Promise.race([fetch(u), new Promise((_, rej) => setTimeout(() => rej(new Error('timeout')), 10000))]);
                            const t = await r.text();
                            try {
                                const d = JSON.parse(t);
                                return { ok: true, n: (d.comments||[]).length, hasMore: d.has_more,
                                    nextCursor: d.cursor, total: d.total,
                                    comments: (d.comments||[]).map(c => ({ cid: c.cid, text: c.text, digg: c.digg_count,
                                        reply_total: c.reply_comment_total, ip: (c.ip_label || {}).location || '',
                                        ctime: c.create_time, user: (c.user || {}).nickname || '',
                                        uid: String((c.user || {}).uid || (c.user || {}).sec_uid || '') })) };
                            } catch(e) { return { ok: false }; }
                        }""",
                        url,
                    ), timeout=20)
                except Exception:
                    r = {"ok": False}
                if not r.get("ok") or not r.get("n"):
                    meta["stop"] = "empty_or_wall"
                    break
                meta["pages"] += 1
                if page_total is None and r.get("total") is not None:
                    page_total = int(r["total"])
                    meta["total_hint"] = page_total
                for c in r["comments"]:
                    if c["cid"] in comments:
                        continue
                    comments[c["cid"]] = {
                        "platform": "douyin",
                        "comment_id": c["cid"],
                        "author_name": c["user"] or "",
                        "content": c["text"] or "",
                        "like_count": int(c["digg"] or 0),
                        "reply_count": int(c["reply_total"] or 0),
                        "published_at": None,
                        "ip_location": c["ip"] or "",
                        "create_time": c["ctime"],
                        "parent_comment_id": None,
                        "raw": {"ip_label": {"location": c["ip"] or ""}},
                    }
                if not r.get("hasMore"):
                    meta["stop"] = "natural_end"
                    break
                cursor = int(r.get("nextCursor") or (cursor + 20))
                await page.wait_for_timeout(900)

            # 楼中楼：对 reply_total>0 的主评抓回复（整体预算 90s，防慢速死循环）
            if self.max_replies_per_comment > 0:
                reply_roots = [c for c in comments.values() if (c["reply_count"] or 0) > 0][:20]
                reply_deadline = asyncio.get_event_loop().time() + 30
                m = re.search(r"aweme_id=(\d+)", first_url) or re.search(r"item_id=(\d+)", first_url)
                aid = m.group(1) if m else aweme_id
                reply_base = first_url.split("?")[0].replace("comment/list/", "comment/list/reply/")
                for root in reply_roots:
                    if meta["replies"] >= self.max_replies_per_comment * 10:
                        break
                    if asyncio.get_event_loop().time() > reply_deadline:
                        meta["stop"] = meta.get("stop", "") + " | replies_deadline"
                        break
                    rcursor = 0
                    for _ in range(8):
                        u = f"{reply_base}?item_id={aid}&comment_id={root['comment_id']}&cursor={rcursor}&count=20&device_platform=webapp&aid=6383"
                        self.requests += 1
                        try:
                            r = await asyncio.wait_for(page.evaluate(
                                """async (u) => {
                                    const r = await Promise.race([fetch(u), new Promise((_, rej) => setTimeout(() => rej(new Error('timeout')), 10000))]);
                                    const t = await r.text();
                                    try {
                                        const d = JSON.parse(t);
                                        return { ok: true, hasMore: d.has_more, nextCursor: d.cursor,
                                            n: (d.comments||[]).length,
                                            comments: (d.comments||[]).map(c => ({ cid: c.cid, text: c.text, digg: c.digg_count,
                                                user: (c.user || {}).nickname || '', reply_id: (c.reply_comment || {}).comment_id || c.cid })) };
                                    } catch(e) { return { ok: false }; }
                                }""",
                                u,
                            ), timeout=20)
                        except Exception:
                            r = {"ok": False}
                        if not r.get("ok") or not r.get("n"):
                            break
                        for c in r["comments"]:
                            rid = c["reply_id"] or c["cid"]
                            if rid in comments:
                                continue
                            comments[rid] = {
                                "platform": "douyin",
                                "comment_id": rid,
                                "author_name": c["user"] or "",
                                "content": c["text"] or "",
                                "like_count": int(c["digg"] or 0),
                                "reply_count": 0,
                                "published_at": None,
                                "ip_location": "",
                                "create_time": c.get("ctime"),
                                "parent_comment_id": root["comment_id"],
                                "raw": {},
                            }
                            meta["replies"] += 1
                        if not r.get("hasMore"):
                            break
                        rcursor = int(r.get("nextCursor") or (rcursor + 20))
                        await page.wait_for_timeout(700)

            await browser.close()

        meta["first_page_total"] = page_total
        return list(comments.values()), meta
