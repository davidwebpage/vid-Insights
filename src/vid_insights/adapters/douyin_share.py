"""抖音公开分享页适配器：解析分享口令/短链/长链，从公开分享页取作品元信息与互动统计。

能力边界（2026-12-28 实测）：
- 可得：标题、作者、发布时间、点赞/评论/分享/收藏计数、话题标签、封面
- 不可得：评论列表、弹幕（分享页 SSR 不含；官方开放平台评论接口也已下线）。
  评论分析需等爬虫兜底插槽或第三方数据服务。

链路（均走公开页面，无登录态、不绕风控）：
1. 口令清洗：从「7.15 复制打开抖音，看看【xx的作品】... https://v.douyin.com/xxxx/ ...」
   这类整段分享文本里提取链接或作品 ID
2. 游客 ttwid 注册（字节官方公开端点，浏览器行为同款）
3. 短链 302 还原出作品 ID（v.douyin.com → iesdouyin.com/share/video/{id}/）
4. 带 ttwid 请求分享页，解析 window._ROUTER_DATA → videoInfoRes.item_list[0]

实测注意：分享页对「已删除/不可见」作品返回 status_code=0 但 item_list 为空 +
filter_list=SYSTEM_ITEM_NOT_EXIST——必须检查 filter_list，不能只看 HTTP 200。
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone

import httpx

from .base import NOT_FOUND, RATE_LIMITED, UPSTREAM_CHANGED, AdapterError

_TTWID_REGISTER_URL = "https://ttwid.bytedance.com/ttwid/union/register/"
_TTWID_PAYLOAD = {
    "region": "cn",
    "aid": 6383,
    "needFid": False,
    "service": "www.douyin.com",
    "migrate_info": {"ticket": "", "source": "node"},
    "cbUrlProtocol": "https",
    "union": True,
}

# 作品 ID：纯数字，出现在 /video/{id}、/note/{id}、modal_id=、纯文本里
_AWEME_ID_RE = re.compile(r"(?:/(?:video|note)/|\bmodal_id=|\bitem_id=)(\d{15,20})|\b(\d{18,19})\b")
_SHORT_LINK_RE = re.compile(r"https?://v\.douyin\.com/[0-9A-Za-z_-]{5,}/?")
_UA_MOBILE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1"
)


def extract_douyin_target(text: str) -> str:
    """从分享口令/链接/纯 ID 中提取采集目标：优先短链 URL，其次作品 ID。"""
    t = (text or "").strip()
    m = _SHORT_LINK_RE.search(t)
    if m:
        return m.group(0)
    for pattern in (r"(?:/|modal_id=|item_id=)(\d{15,20})", r"\b(\d{18,19})\b"):
        m = re.search(pattern, t)
        if m:
            return m.group(1)
    raise AdapterError(NOT_FOUND, "douyin", f"无法从输入中解析抖音链接或作品 ID：{t[:80]}")


class DouyinShareAdapter:
    """抖音分享页公开链路。comments/danmaku 明确不可用，让调度层直接跳过而不是报错。"""

    platform = "douyin"
    capabilities = {
        "fetch_work": True,       # 分享页公开元信息
        "fetch_comments": False,  # SSR 无评论数据
        "fetch_danmaku": False,   # 抖音没有弹幕体系
        "search": False,
    }

    def __init__(self, rate_seconds: float = 1.0):
        self.rate_seconds = max(rate_seconds, 0.5)
        self._last_request_ts = 0.0
        self.requests = 0
        self.throttle_seconds = 0.0
        self._ttwid = ""
        self._client: httpx.Client | None = None

    # ---------- 网络 ----------
    def _throttle(self) -> None:
        wait = self.rate_seconds - (time.monotonic() - self._last_request_ts)
        if wait > 0:
            self.throttle_seconds += wait
            time.sleep(wait)
        self._last_request_ts = time.monotonic()
        self.requests += 1

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=20, follow_redirects=False, headers={"User-Agent": _UA_MOBILE})
        return self._client

    def _register_ttwid(self) -> str:
        """向字节官方公开端点注册游客 ttwid（分享页无 ttwid 时 SSR 只给壳不给数据）。"""
        self._throttle()
        resp = self._http().post(_TTWID_REGISTER_URL, json=_TTWID_PAYLOAD)
        resp.raise_for_status()
        set_cookie = ""
        for value in resp.headers.get_list("set-cookie"):
            first = value.split(";", 1)[0].strip()
            name, _, val = first.partition("=")
            if name.strip() == "ttwid" and val.strip():
                set_cookie = val.strip()
                break
        if not set_cookie:
            raise AdapterError(RATE_LIMITED, "douyin", "ttwid 注册成功但响应未携带 ttwid cookie", retriable=True)
        return set_cookie

    def _ensure_ttwid(self) -> str:
        if not self._ttwid:
            self._ttwid = self._register_ttwid()
        return self._ttwid

    # ---------- 解析 ----------
    def resolve_aweme_id(self, target: str) -> str:
        """短链跟随 302 还原作品 ID；已是纯 ID 则直接返回。"""
        if re.fullmatch(r"\d{15,20}", target):
            return target
        self._throttle()
        try:
            resp = self._http().get(target if target.startswith("http") else f"https://{target}")
        except httpx.HTTPError as exc:
            raise AdapterError(RATE_LIMITED, "douyin", f"短链解析网络错误：{exc}", retriable=True) from exc
        location = resp.headers.get("location", "")
        m = re.search(r"/(?:video|note|slides)/(\d{15,20})", location)
        if not m:
            if "/share/user/" in location or "/user/" in location:
                raise AdapterError(NOT_FOUND, "douyin", "短链指向的是用户主页，不是单个作品——请分享具体作品（在作品页点分享→复制链接）")
            raise AdapterError(
                UPSTREAM_CHANGED,
                "douyin",
                f"短链 302 未返回作品 ID（status={resp.status_code}，location={location[:80]}）",
            )
        return m.group(1)

    def _fetch_share_page(self, aweme_id: str) -> dict:
        """请求分享页并平衡截取 window._ROUTER_DATA 的 JSON。"""
        self._throttle()
        ttwid = self._ensure_ttwid()
        last_err: Exception | None = None
        for kind in ("video", "note", "slides"):  # 视频 / 图文 / 图集三种页面形态，字段同源（slides 页本身是壳，数据落在 video/note 页）
            try:
                resp = self._http().get(
                    f"https://www.iesdouyin.com/share/{kind}/{aweme_id}/",
                    headers={"Cookie": f"ttwid={ttwid}", "Referer": "https://www.douyin.com/"},
                )
            except httpx.HTTPError as exc:
                last_err = exc
                continue
            if resp.status_code != 200:
                last_err = AdapterError(RATE_LIMITED, "douyin", f"分享页 HTTP {resp.status_code}", retriable=True)
                continue
            html = resp.text
            start = html.find("window._ROUTER_DATA")
            if start < 0:
                last_err = AdapterError(UPSTREAM_CHANGED, "douyin", "分享页不再内嵌 _ROUTER_DATA（页面结构变化）")
                continue
            seg = html[start + len("window._ROUTER_DATA"):]
            seg = seg.lstrip()
            if seg.startswith("="):
                seg = seg[1:].lstrip()
            data = _balanced_json(seg)
            if data is None:
                last_err = AdapterError(UPSTREAM_CHANGED, "douyin", "_ROUTER_DATA JSON 截取失败（页面结构变化）")
                continue
            for page in (data.get("loaderData") or {}).values():
                if isinstance(page, dict) and isinstance(page.get("videoInfoRes"), dict):
                    items = page["videoInfoRes"].get("item_list") or []
                    filters = page["videoInfoRes"].get("filter_list") or []
                    if items:
                        return items[0]
                    reason = (filters[0] or {}).get("filter_reason") if filters else "EMPTY_ITEM_LIST"
                    last_err = AdapterError(
                        NOT_FOUND,
                        "douyin",
                        _friendly_not_found(reason, aweme_id),
                    )
        if isinstance(last_err, AdapterError):
            raise last_err
        raise AdapterError(RATE_LIMITED, "douyin", f"分享页请求失败：{last_err}", retriable=True)

    # ---------- 对外 ----------
    def fetch_work(self, target: str) -> dict:
        """target 为分享口令/链接/纯 ID。返回与 B 站适配器同构的 work_data。"""
        aweme_id = self.resolve_aweme_id(extract_douyin_target(target))
        item = self._fetch_share_page(aweme_id)
        return self._normalize(item, aweme_id)

    def _normalize(self, item: dict, aweme_id: str) -> dict:
        author = item.get("author") or {}
        stats = item.get("statistics") or {}
        create_ts = item.get("create_time")
        published_at = datetime.fromtimestamp(int(create_ts), tz=timezone.utc) if create_ts else None
        # 视频/图集的时长口径不同（图集无 duration），缺省 0
        try:
            duration_ms = int(item.get("duration") or 0)
        except (TypeError, ValueError):
            duration_ms = 0
        tags = [t.get("hashtag_name") for t in (item.get("text_extra") or []) if (t.get("hashtag_name") or "").strip()]
        cover_urls = (((item.get("video") or {}).get("cover") or {}).get("url_list")) or []
        # 播放/预览素材：视频作品拼 302 播放链（video 标签可直接吃，CORS *）；图集作品取图片列表
        pa_uri = ((item.get("video") or {}).get("play_addr") or {}).get("uri") or ""
        video_play_url = ""
        if pa_uri and "://" not in pa_uri:
            video_play_url = f"https://aweme.snssdk.com/aweme/v1/play/?video_id={pa_uri}&ratio=720p&line=0"
        images = [((im.get("url_list") or [""])[0]) for im in (item.get("images") or []) if im.get("url_list")]
        # BGM 元数据（公开链路只有曲名/作者，无音频流；前端展示曲目条）
        music = item.get("music") or {}
        music_info = {"title": music.get("title") or "", "author": music.get("author") or "", "duration_s": int(music.get("duration") or 0)} if music.get("title") else None
        return {
            "platform": "douyin",
            "work_id": aweme_id,
            "title": (item.get("desc") or "").strip() or f"抖音作品 {aweme_id}",
            "author_name": author.get("nickname") or "",
            "author_id": author.get("unique_id") or author.get("short_id") or "",
            "published_at": published_at,
            "duration_s": duration_ms // 1000,
            "desc": (item.get("desc") or "").strip(),
            "stats": {
                "play": int(stats.get("play_count") or 0),   # 分享页恒为 0（平台不公开），面板显示 0 时需注明
                "like": int(stats.get("digg_count") or 0),
                "comment": int(stats.get("comment_count") or 0),
                "share": int(stats.get("share_count") or 0),
                "favorite": int(stats.get("collect_count") or 0),
            },
            "tags": [t for t, _ in _dedupe(tags)],
            "cover_url": cover_urls[0] if cover_urls else "",
            "video_play_url": video_play_url,
            "images": images[:10],
            "aweme_type": item.get("aweme_type"),
            # media 字段同时注入 raw：API 层从 work.raw 透出，前端据此渲染抖音预览
            "raw": {**item, "cover_url": cover_urls[0] if cover_urls else "", "video_play_url": video_play_url, "images": images[:10], "aweme_type": item.get("aweme_type"), "music_info": music_info},
        }

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None


def _balanced_json(seg: str) -> dict | None:
    """从字符串起点截取第一个平衡的 JSON 对象（分享页 JSON 后面还跟着 </script> 等）。"""
    depth = 0
    in_str = False
    esc = False
    for idx, ch in enumerate(seg):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(seg[: idx + 1])
                except json.JSONDecodeError:
                    return None
    return None


def _friendly_not_found(reason: str, aweme_id: str) -> str:
    mapping = {
        "SYSTEM_ITEM_NOT_EXIST": "作品不存在或已下架（分享页明确返回 SYSTEM_ITEM_NOT_EXIST）",
        "AWEME_ANOTHER_LOGIN": "作品仅对特定用户可见",
    }
    return f"{mapping.get(reason, f'平台未返回作品数据（{reason}）')}：{aweme_id}"


def _dedupe(seq: list) -> list:
    seen = set()
    out = []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append((x, None))
    return out
