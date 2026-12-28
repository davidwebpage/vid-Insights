"""B 站公开链路适配器：直接调用 B 站公开 Web 接口（无需登录，全站公开数据可读）。

覆盖能力：作品信息 / 评论（按热度翻页）/ 弹幕（按 cid 拉 XML）。
限速：每次请求之间强制间隔（默认 1.2s），宁慢勿封。
"""

from __future__ import annotations

import hashlib
import json
import time
from uuid import uuid4
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

import httpx

from pathlib import Path

from .base import NOT_FOUND, RATE_LIMITED, UPSTREAM_CHANGED, AdapterError


def _settings_or_none():
    """延迟读取 settings（适配器单测可能不初始化数据库/配置）。"""
    try:
        from ..settings import get_settings

        return get_settings()
    except Exception:
        return None


def extract_bvid(text: str) -> str:
    """从纯 BV 号或完整链接（含 b23.tv 短链以外的长链）中提取 BV 号。"""
    import re

    match = re.search(r"(BV[0-9A-Za-z]{10})", text or "")
    if not match:
        raise AdapterError(NOT_FOUND, "bilibili", f"无法从输入中解析 BV 号：{text[:80]}")
    return match.group(1)


class BilibiliAdapter:
    platform = "bilibili"
    capabilities = {
        "fetch_work": True,
        "fetch_comments": True,
        "fetch_danmaku": True,
        "search": False,  # M2 增加：公开搜索接口
    }

    UA = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )

    # WBI 签名的密钥置换表（B 站前端公开算法，用于评论 wbi/main 接口）
    _WBI_TAB = [
        46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
        33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61,
        26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36,
        20, 34, 44, 52,
    ]

    def __init__(self, rate_seconds: float = 1.2, data_dir=None, cookie: str | None = None, cookie_file: str | None = None):
        self.rate_seconds = max(rate_seconds, 0.5)
        self._anon_buvid = self._load_or_create_buvid(data_dir)
        # 可选登录态：B 站自 2026 年起对匿名评论接口只回 3 条/页（is_end=True 无法翻页）。
        # 配置了登录 Cookie（SESSDATA 等）时，评论接口按登录态返回正常分页；未配置则仍是匿名 3 条上限。
        self.cookie_source = "anonymous"
        self._login_cookie = ""
        explicit_cookie_file = cookie_file is not None
        if cookie is None:
            cookie = getattr(_settings_or_none(), "bili_cookie", "") or ""
        if not cookie and cookie_file is None:
            cookie_file = getattr(_settings_or_none(), "bili_cookie_file", "") or ""
        if not cookie and cookie_file:
            try:
                cookie = Path(cookie_file).expanduser().read_text(encoding="utf-8").strip()
            except OSError:
                cookie = ""
        if not cookie and not explicit_cookie_file and data_dir is not None:
            # 前端扫码登录成功后保存在 data/bili_cookie.json 的登录态（优先级低于 .env / cookie_file 显式配置）
            try:
                from .bili_login import load_saved_cookie

                saved = load_saved_cookie(data_dir)
                cookie = (saved or {}).get("cookie") or ""
            except Exception:
                cookie = ""
        self._login_cookie = " ".join((cookie or "").split())
        if self._login_cookie:
            self.cookie_source = "login"
        self._client = httpx.Client(
            headers={"User-Agent": self.UA, "Referer": "https://www.bilibili.com/"},
            timeout=15.0,
            follow_redirects=True,
        )
        # Cookie 走 client.cookies：登录态整串解析；匿名只带 buvid3
        if self._login_cookie:
            self._client.headers["Cookie"] = self._login_cookie + ("" if "buvid3=" in self._login_cookie else f"; buvid3={self._anon_buvid}")
        else:
            self._client.headers["Cookie"] = f"buvid3={self._anon_buvid}"
        self._last_request = 0.0
        self._mixin_key = ""
        # 请求统计：Trace 里展示每个节点真实的 HTTP 次数与限速等待
        self.requests = 0
        self.throttle_seconds = 0.0
        # 最近一次 fetch_comments 的覆盖率诊断（采集流水线写入 Trace 与返回值）
        self.last_comment_stats: dict = {}

    @property
    def logged_in(self) -> bool:
        return bool(self._login_cookie)

    def reset_identity(self) -> str:
        """丢弃当前登录 Cookie，回退为匿名设备身份（用于验证登录态是否真的生效 / 被风控时降级）。"""
        self._login_cookie = ""
        self.cookie_source = "anonymous"
        self._client.headers["Cookie"] = f"buvid3={self._anon_buvid}"
        return self._anon_buvid

    @staticmethod
    def _load_or_create_buvid(data_dir) -> str:
        """加载或生成稳定的 buvid3 设备身份（实测：缺失会被 -352 风控拦截楼中楼接口）。"""
        path = (data_dir / "bili_identity.json") if data_dir else None
        if path and path.exists():
            try:
                buvid = json.loads(path.read_text(encoding="utf-8")).get("buvid3")
                if buvid:
                    return buvid
            except Exception:
                pass
        buvid = str(uuid4())
        if path:
            try:
                path.write_text(json.dumps({"buvid3": buvid}), encoding="utf-8")
            except Exception:
                pass
        return buvid

    # ---------- 基础 ----------
    def _throttle(self) -> None:
        wait = self.rate_seconds - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)
            self.throttle_seconds += wait
        self._last_request = time.monotonic()

    def _get_json(self, url: str, params: dict | None = None) -> dict:
        self._throttle()
        self.requests += 1
        resp = self._client.get(url, params=params)
        if resp.status_code in (412, 429):
            raise AdapterError(RATE_LIMITED, self.platform, f"HTTP {resp.status_code}，被限流", retriable=True)
        if resp.status_code != 200:
            raise AdapterError(UPSTREAM_CHANGED, self.platform, f"HTTP {resp.status_code}")
        body = resp.json()
        code = body.get("code")
        if code == 0:
            return body.get("data") or {}
        if code in (-400, -404):
            raise AdapterError(NOT_FOUND, self.platform, body.get("message", "not found"))
        if code in (-352, -412, -799):
            raise AdapterError(RATE_LIMITED, self.platform, body.get("message", "风控拦截"), retriable=True)
        raise AdapterError(UPSTREAM_CHANGED, self.platform, f"code={code} {body.get('message', '')}")

    # ---------- WBI 签名（评论接口必需） ----------
    def _get_mixin_key(self) -> str:
        """从 nav 接口的 wbi_img 里取两个 32 位文件名，按置换表重排得到签名密钥。

        注意：nav 接口匿名访问返回 code=-101（未登录），但 data.wbi_img 照常返回，直接解析。
        """
        if self._mixin_key:
            return self._mixin_key
        self._throttle()
        self.requests += 1
        resp = self._client.get("https://api.bilibili.com/x/web-interface/nav")
        if resp.status_code != 200:
            raise AdapterError(UPSTREAM_CHANGED, self.platform, f"nav 接口 HTTP {resp.status_code}")
        wbi = ((resp.json().get("data") or {}).get("wbi_img")) or {}
        if not wbi.get("img_url"):
            raise AdapterError(RATE_LIMITED, self.platform, "nav 未返回 wbi 密钥，可能被风控", retriable=True)

        def filename(url: str) -> str:
            return (url or "").rsplit("/", 1)[-1].split(".")[0]

        raw = filename(wbi.get("img_url", "")) + filename(wbi.get("sub_url", ""))
        self._mixin_key = "".join(raw[i] for i in self._WBI_TAB if i < len(raw))[:32]
        return self._mixin_key

    def warm_wbi(self) -> str:
        """预热 WBI 签名密钥（采集流水线在拉评论前显式调用，让这一步在 Trace 里可见）。"""
        return self._get_mixin_key()

    def _signed_params(self, params: dict) -> dict:
        """对查询参数做 WBI 签名：加 wts 时间戳 → 过滤特殊字符 → 按 key 排序 → md5(query+key)。"""
        mixin = self._get_mixin_key()
        signed = dict(params)
        signed["wts"] = int(time.time())
        cleaned = {k: "".join(ch for ch in str(v) if ch not in "!'()*") for k, v in signed.items()}
        query = urlencode(dict(sorted(cleaned.items())), quote_via=quote)
        cleaned["w_rid"] = hashlib.md5((query + mixin).encode("utf-8")).hexdigest()
        return cleaned

    # ---------- 能力 ----------
    def _normalize_reply(self, r: dict, parent_rpid: str | None = None) -> dict:
        """把 B 站评论/楼中楼响应统一成内部结构。"""
        return {
            "platform": self.platform,
            "comment_id": str(r.get("rpid", "")),
            "parent_comment_id": parent_rpid,
            "author_name": (r.get("member") or {}).get("uname", ""),
            "content": ((r.get("content") or {}).get("message", "") or "").strip(),
            "like_count": int(r.get("like", 0)),
            "reply_count": int(r.get("rcount", 0)),
            "published_at": datetime.fromtimestamp(r.get("ctime", 0), tz=timezone.utc) if r.get("ctime") else None,
            "raw": r,
        }

    def fetch_work(self, bvid: str) -> dict:
        """作品信息，归一化为统一结构。"""
        data = self._get_json("https://api.bilibili.com/x/web-interface/view", {"bvid": bvid})
        stat = data.get("stat") or {}
        owner = data.get("owner") or {}
        return {
            "platform": self.platform,
            "work_id": data.get("bvid", bvid),
            "aid": str(data.get("aid", "")),
            "cid": str(data.get("cid", "")),
            "title": data.get("title", ""),
            "author_name": owner.get("name", ""),
            "author_id": str(owner.get("mid", "")),
            "published_at": datetime.fromtimestamp(data.get("pubdate", 0), tz=timezone.utc)
            if data.get("pubdate")
            else None,
            "duration_s": int(data.get("duration", 0)),
            "desc": data.get("desc", ""),
            "pic": data.get("pic", ""),  # 封面：分析面板播放器区域的占位图
            "tname": data.get("tname_v2") or data.get("tname") or "",  # 分区
            "copyright": int(data.get("copyright") or 0),  # 1 自制 2 转载
            "dimension": data.get("dimension") or {},
            "stats": {
                "play": stat.get("view", 0),
                "danmaku_count": stat.get("danmaku", 0),
                "reply": stat.get("reply", 0),
                "favorite": stat.get("favorite", 0),
                "coin": stat.get("coin", 0),
                "share": stat.get("share", 0),
                "like": stat.get("like", 0),
            },
            "raw": data,
        }

    def fetch_comments(self, aid: str, max_comments: int = 100, sort: int = 2) -> list[dict]:
        """按热度拉取一级评论（wbi/main 游标分页；匿名旧接口每页只回 3 条，不可用）。

        max_comments 是硬上限；实际抓取量还受服务端返回与安全页数上限约束。
        """
        mode = 3 if sort == 2 else 2  # 3=按热度 2=按时间
        comments: list[dict] = []
        offset = ""
        pages = 0
        seen_ids: set[str] = set()
        server_total: int | None = None
        stop_reason = ""
        # 安全页数上限：每页最多约 20 条，页数随目标量走，另封顶 1000 页（≈2万条，约 20 分钟）
        max_pages = max(1, min((max_comments + 19) // 20 + 2, 1000))
        for _ in range(max_pages):
            pagination = json.dumps({"offset": offset}, ensure_ascii=False)
            data = self._get_json(
                "https://api.bilibili.com/x/v2/reply/wbi/main",
                self._signed_params({"oid": aid, "type": 1, "mode": mode, "plat": 1, "pagination_str": pagination}),
            )
            pages += 1
            cursor = data.get("cursor") or {}
            if cursor.get("all_count") is not None:
                server_total = int(cursor.get("all_count") or 0)
            replies = data.get("replies") or []
            if not replies:
                stop_reason = "empty_page"
                break
            fresh = 0
            for r in replies:
                item = self._normalize_reply(r)
                if item["comment_id"] in seen_ids:
                    continue  # 翻页边界偶尔会重复返回同一条，按 rpid 去重
                seen_ids.add(item["comment_id"])
                comments.append(item)
                fresh += 1
                if len(comments) >= max_comments:
                    break
            if len(comments) >= max_comments:
                stop_reason = "reached_target"
                break
            next_offset = (cursor.get("pagination_reply") or {}).get("next_offset")
            # 关键：匿名请求时服务端每页只回 3 条且 cursor.is_end=True（next_offset 为空）。
            # 以前直接 break 当成「抓完了」，实际是全站上千条评论只拿到了第一页的 3 条。
            if cursor.get("is_end") or not next_offset:
                stop_reason = "upstream_is_end"
                break
            if fresh == 0:
                stop_reason = "no_new_items"
                break
            offset = next_offset if isinstance(next_offset, str) else json.dumps(next_offset, ensure_ascii=False)

        fetched = len(comments)
        capped = stop_reason == "upstream_is_end" and server_total is not None and server_total > fetched
        if capped:
            reason = (
                "匿名接口每页只返回 3 条且 is_end=True，无法翻页：请配置 VID_INSIGHTS_BILI_COOKIE（登录后的 SESSDATA）后重采"
                if not self.logged_in
                else "登录态下接口仍提前返回 is_end（可能被风控或评论已关闭），未能取满"
            )
            coverage = "capped_by_platform"
        elif server_total and fetched < min(server_total, max_comments) and stop_reason not in ("reached_target",):
            coverage = "partial"
            reason = f"仅取到 {fetched} 条（全站 {server_total} 条），停止原因：{stop_reason}"
        elif server_total and fetched < server_total and stop_reason == "reached_target":
            coverage = "target_reached"
            reason = f"已按设定上限采集 {fetched} 条（全站 {server_total} 条）；调大评论上限可继续采集"
        else:
            coverage = "complete"
            reason = ""
        self.last_comment_stats = {
            "fetched": fetched,
            "pages": pages,
            "server_total": server_total,
            "target": max_comments,
            "coverage": coverage,
            "coverage_ratio": round(fetched / server_total * 100, 1) if server_total else None,
            "stop_reason": stop_reason,
            "capped": bool(capped),
            "auth": self.cookie_source,
            "note": reason,
        }
        return comments[:max_comments]

    def fetch_comment_replies(self, aid: str, root_rpid: str, max_replies: int = 20) -> list[dict]:
        """拉取一条主评论的楼中楼（旧接口，匿名可用，无需 WBI 签名）。"""
        replies: list[dict] = []
        page = 1
        while len(replies) < max_replies and page <= 10:  # 页数上限防异常响应死循环
            data = self._get_json(
                "https://api.bilibili.com/x/v2/reply/reply",
                {"type": 1, "oid": aid, "root": root_rpid, "pn": page, "ps": 20},
            )
            rows = data.get("replies") or []
            if not rows:
                break
            for r in rows:
                replies.append(self._normalize_reply(r, parent_rpid=root_rpid))
            page_size = (data.get("page") or {}).get("size") or 20
            if len(rows) < page_size:
                break
            page += 1
        return replies[:max_replies]

    def fetch_danmaku(self, cid: str, max_danmaku: int = 500) -> list[dict]:
        """按 cid 拉弹幕 XML，归一化为 {offset_ms, content, sender_hash, mode, color, sent_unix, pool, dmid}。

        p 属性格式：出现秒数, 模式, 字号, 颜色(十进制), 发送时间戳, 弹幕池, 发送者hash, dmid, id
        老版本只有前 8 段，因此 dmid 之后字段按长度兜底。
        """
        self._throttle()
        self.requests += 1
        resp = self._client.get(f"https://comment.bilibili.com/{cid}.xml")
        if resp.status_code in (412, 429):
            raise AdapterError(RATE_LIMITED, self.platform, "弹幕接口被限流", retriable=True)
        if resp.status_code != 200:
            raise AdapterError(UPSTREAM_CHANGED, self.platform, f"弹幕接口 HTTP {resp.status_code}")
        danmaku: list[dict] = []
        try:
            root = ET.fromstring(resp.content)
        except ET.ParseError as exc:
            raise AdapterError(UPSTREAM_CHANGED, self.platform, f"弹幕 XML 解析失败: {exc}") from exc
        for node in root.iter("d"):
            p = (node.get("p") or "").split(",")
            offset_ms = int(float(p[0]) * 1000) if p and p[0] else 0
            def _int(idx: int) -> int | None:
                try:
                    return int(float(p[idx])) if len(p) > idx and p[idx] not in ("", "null") else None
                except (TypeError, ValueError):
                    return None
            danmaku.append(
                {
                    "offset_ms": offset_ms,
                    "content": (node.text or "").strip(),
                    "sender_hash": p[6] if len(p) > 6 else "",
                    "mode": _int(1),
                    "color": _int(3),
                    "sent_unix": _int(4),
                    "pool": _int(5),
                    "dmid": p[7] if len(p) > 7 else "",
                }
            )
            if len(danmaku) >= max_danmaku:
                break
        return danmaku

    # ---------- 作品补充数据：博主 / 标签 / 播放器元信息 / 官方 AI 总结 / 字幕 ----------
    def _get_body(self, url: str, params: dict | None = None) -> dict:
        """只做 HTTP 与风控检查、返回完整响应体；code 非 0 交给调用方决定（有的 code 表示「没有」而不是出错）。"""
        self._throttle()
        self.requests += 1
        resp = self._client.get(url, params=params)
        if resp.status_code in (412, 429):
            raise AdapterError(RATE_LIMITED, self.platform, f"HTTP {resp.status_code}，被限流", retriable=True)
        if resp.status_code != 200:
            raise AdapterError(UPSTREAM_CHANGED, self.platform, f"HTTP {resp.status_code}")
        try:
            return resp.json() or {}
        except ValueError as exc:
            raise AdapterError(UPSTREAM_CHANGED, self.platform, "响应不是 JSON") from exc

    def fetch_author(self, mid: str) -> dict:
        """博主公开资料：等级 / 认证 / 签名 + 粉丝数 / 关注数。两个接口互不依赖，任一失败不影响另一个。"""
        out: dict = {"mid": str(mid or ""), "errors": []}
        try:
            info = self._get_json("https://api.bilibili.com/x/space/wbi/acc/info", self._signed_params({"mid": mid}))
            official = info.get("official") or {}
            out.update(
                name=info.get("name", ""),
                face=info.get("face", ""),
                sign=info.get("sign", ""),
                level=int(info.get("level") or 0),
                official_title=official.get("title", "") if official.get("role") else "",
                vip_status=int(((info.get("vip") or {}).get("status")) or 0),
                archive_count=int(info.get("archive_count") or 0),
            )
        except AdapterError as exc:
            out["errors"].append(f"acc/info: {exc.message[:80]}")
        try:
            stat = self._get_json("https://api.bilibili.com/x/relation/stat", {"vmid": mid})
            out["follower"] = int(stat.get("follower") or 0)
            out["following"] = int(stat.get("following") or 0)
        except AdapterError as exc:
            out["errors"].append(f"relation/stat: {exc.message[:80]}")
        return out

    def fetch_tags(self, bvid: str) -> list[dict]:
        """视频标签。B 站已不再下发标签点击量（count.view 恒为 0），保留字段供接口恢复时自动显示。"""
        rows = self._get_json("https://api.bilibili.com/x/tag/archive/tags", {"bvid": bvid})
        tags: list[dict] = []
        for r in rows or []:
            if not isinstance(r, dict) or not r.get("tag_name"):
                continue
            cnt = r.get("count") or {}
            tags.append(
                {
                    "name": r.get("tag_name", ""),
                    "likes": int(r.get("likes") or 0),
                    "use": int(cnt.get("use") or 0) if isinstance(cnt, dict) else 0,
                    "view": int(cnt.get("view") or 0) if isinstance(cnt, dict) else 0,
                }
            )
        return tags

    def fetch_player_meta(self, bvid: str, cid: str) -> dict:
        """播放器元信息：实时在线人数、章节看点、字幕清单（含 AI 字幕）。"""
        d = self._get_json("https://api.bilibili.com/x/player/wbi/v2", self._signed_params({"bvid": bvid, "cid": cid}))
        subs = ((d.get("subtitle") or {}).get("subtitles")) or []
        return {
            "online_count": int(d.get("online_count") or 0),
            "need_login_subtitle": bool(d.get("need_login_subtitle")),
            "view_points": [
                {
                    "from_s": int(vp.get("from") or 0),
                    "to_s": int(vp.get("to") or 0),
                    "content": (vp.get("content") or "").strip(),
                    "img": vp.get("img") or "",
                }
                for vp in (d.get("view_points") or [])
                if isinstance(vp, dict) and vp.get("content")
            ],
            "subtitles": [
                {
                    "lan": s.get("lan", ""),
                    "lan_doc": s.get("lan_doc", ""),
                    "url": s.get("subtitle_url") or "",
                    "ai": str(s.get("lan", "")).startswith("ai-"),
                }
                for s in subs
                if isinstance(s, dict)
            ],
        }

    def fetch_ai_conclusion(self, bvid: str, cid: str, up_mid: str) -> dict | None:
        """B 站官方「AI 视频总结」（基于字幕+弹幕生成）。需要登录态，且并非所有视频都有：
        code=-1 / 空结果表示「没有总结」而不是故障，统一返回 None。"""
        try:
            body = self._get_body(
                "https://api.bilibili.com/x/web-interface/view/conclusion/get",
                self._signed_params({"bvid": bvid, "cid": cid, "up_mid": up_mid}),
            )
        except AdapterError:
            return None
        result = body.get("model_result") or {}
        summary = (result.get("summary") or "").strip()
        if body.get("code") not in (0, None) or not summary:
            return None
        outline = []
        for o in result.get("outline") or []:
            if isinstance(o, dict) and o.get("title"):
                outline.append({"title": o.get("title", ""), "timestamp": int(o.get("timestamp") or 0)})
        return {"summary": summary, "outline": outline, "stid": str(body.get("stid") or "")}

    def fetch_subtitle(self, url: str) -> list[dict]:
        """下载字幕 JSON，返回 [{from_s, content}]。url 形如 //aisubtitle.hdslb.com/...，需补协议头。"""
        if url.startswith("//"):
            url = "https:" + url
        self._throttle()
        self.requests += 1
        resp = self._client.get(url)
        if resp.status_code != 200:
            raise AdapterError(UPSTREAM_CHANGED, self.platform, f"字幕接口 HTTP {resp.status_code}")
        body = (resp.json() or {}).get("body") or []
        return [
            {"from_s": float(x.get("from") or 0), "content": str(x.get("content") or "").strip()}
            for x in body
            if isinstance(x, dict) and x.get("content")
        ]

    def close(self) -> None:
        self._client.close()
