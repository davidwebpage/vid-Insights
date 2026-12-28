"""作品补充数据：博主资料 / 视频标签 / 播放器元信息 / 官方 AI 总结，以及基于字幕的视频内容总结。

与采集流水线分离：这些数据不参与报告统计，只在分析面板展示，按作品缓存到 works.extra。
- profile 默认 24 小时内不重复请求（面板上的刷新可强制重拉）
- 字幕摘要走 LLM，生成后缓存；字幕缺失 / 未配置 LLM 时返回 ok=False 与原因，不抛异常
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

from ..adapters import AdapterError, BilibiliAdapter
from ..settings import get_settings

PROFILE_TTL_HOURS = 24
SUMMARY_CHAR_BUDGET = 9000  # 送入模型的字幕字符上限（超出按行均匀抽样，保留全片覆盖）


class _SummaryHandled(Exception):
    """字幕全部尝试失败时，结果已写入 result，直接跳出主流程。"""


SUMMARY_SYSTEM_PROMPT = (
    "你是视频内容分析师。根据给定的视频字幕（每行带 mm:ss 时间戳），总结这个视频讲了什么。"
    '只输出一个 JSON 对象，格式：'
    '{"summary":"3-5 句话概括视频内容","points":["要点1","要点2","要点3"],'
    '"highlights":[{"time":"mm:ss","content":"这个时间点的看点"}]}。'
    "要求：要点 3-6 条，按视频推进顺序；highlights 最多 5 个，时间必须取字幕里出现的时间戳；"
    "不要输出 JSON 以外的任何文字。"
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _work_cid(raw: dict) -> str:
    """取主分 P 的 cid：优先 raw.cid，其次 pages[0].cid。"""
    if not isinstance(raw, dict):
        return ""
    if raw.get("cid"):
        return str(raw["cid"])
    pages = raw.get("pages") or []
    if pages and isinstance(pages[0], dict) and pages[0].get("cid"):
        return str(pages[0]["cid"])
    return ""


def profile_is_fresh(extra: dict, ttl_hours: int = PROFILE_TTL_HOURS) -> bool:
    at = (extra.get("profile") or {}).get("fetched_at")
    if not at:
        return False
    try:
        dt = datetime.fromisoformat(at)
    except (TypeError, ValueError):
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return _utcnow() - dt < timedelta(hours=ttl_hours)


def public_profile(extra: dict | None) -> dict:
    """works.extra → 面板可直接渲染的结构；缺失的部分为 None / []，前端按缺失降级。"""
    extra = extra or {}
    p = extra.get("profile") or {}
    author = p.get("author") or {}
    return {
        "author": {k: v for k, v in author.items() if k != "errors"} if author else None,
        "tags": p.get("tags") or [],
        "player": p.get("player") or None,
        "ai_conclusion": p.get("ai_conclusion") or None,
        "summary": extra.get("summary") or None,
        "errors": list(p.get("errors") or []) + list(author.get("errors") or []),
        "fetched_at": p.get("fetched_at"),
        "fresh": profile_is_fresh(extra),
        "logged_in": bool(p.get("logged_in")),
    }


def enrich_profile(work_pk: int, refresh: bool = False, recorder=None, parent: int | None = None) -> dict:
    """抓取博主 / 标签 / 播放器元信息 / 官方 AI 总结并写入 works.extra，返回 public_profile。

    recorder 可选：传入 TraceRecorder 时每次 HTTP 对应一个节点，在 Trace 追踪里可见。
    """
    from ..db import session_scope
    from ..models import Work

    with session_scope() as session:
        work = session.get(Work, work_pk)
        if work is None:
            raise LookupError("作品不存在")
        extra = dict(work.extra or {})
        if not refresh and profile_is_fresh(extra):
            return public_profile(extra)
        bvid, mid, raw = work.work_id, work.author_id or "", dict(work.raw or {})

    settings = get_settings()
    adapter = BilibiliAdapter(settings.bili_rate_seconds, data_dir=settings.data_dir)
    cid = _work_cid(raw)
    profile: dict = {"fetched_at": _utcnow().isoformat(), "errors": [], "logged_in": adapter.logged_in}

    def _step(name: str, endpoint: str, run):
        snap = (adapter.requests, adapter.throttle_seconds)
        node = recorder.begin(name, kind="adapter", parent=parent, attrs={"endpoint": endpoint}) if recorder else None
        try:
            value = run()
        except AdapterError as exc:
            profile["errors"].append(f"{name.rsplit('.', 1)[-1]}: {exc.message[:80]}")
            if node is not None:
                recorder.end(node, status="failed", detail=exc.message[:160], attrs={"error_code": exc.code})
            return None
        if node is not None:
            recorder.end(node, status="ok", detail=_step_detail(name, value), attrs={"requests": adapter.requests - snap[0], "throttle_s": round(adapter.throttle_seconds - snap[1], 2)})
        return value

    try:
        if mid:
            author = _step("bilibili.fetch_author", "x/space/wbi/acc/info · x/relation/stat", lambda: adapter.fetch_author(mid))
            if author:
                profile["author"] = author
        else:
            profile["errors"].append("作品缺少 UP 主 mid，无法获取博主数据")
        tags = _step("bilibili.fetch_tags", "x/tag/archive/tags", lambda: adapter.fetch_tags(bvid))
        if tags is not None:
            profile["tags"] = tags
        if cid:
            player = _step("bilibili.fetch_player_meta", "x/player/wbi/v2", lambda: adapter.fetch_player_meta(bvid, cid))
            if player:
                profile["player"] = player
            # 官方 AI 总结需要登录态；匿名时直接跳过，省一次注定失败的请求
            if adapter.logged_in and mid:
                conclusion = _step(
                    "bilibili.fetch_ai_conclusion",
                    "x/web-interface/view/conclusion/get",
                    lambda: adapter.fetch_ai_conclusion(bvid, cid, mid),
                )
                if conclusion:
                    profile["ai_conclusion"] = conclusion
        else:
            profile["errors"].append("作品缺少 cid，无法获取播放器元信息")
    finally:
        adapter.close()

    with session_scope() as session:
        work = session.get(Work, work_pk)
        if work is not None:
            extra = dict(work.extra or {})
            extra["profile"] = profile
            work.extra = extra
    return public_profile(extra)


def _step_detail(name: str, value) -> str:
    if name.endswith("fetch_author") and value:
        return f"{value.get('name', '')} · 粉丝 {value.get('follower', 0)}"
    if name.endswith("fetch_tags") and isinstance(value, list):
        return f"{len(value)} 个标签"
    if name.endswith("fetch_player_meta") and value:
        return f"在线 {value.get('online_count', 0)} · 字幕 {len(value.get('subtitles') or [])} 种 · 章节 {len(value.get('view_points') or [])}"
    if name.endswith("fetch_ai_conclusion"):
        return "官方 AI 总结" if value else "该视频没有官方 AI 总结"
    return ""


def pick_subtitle(subtitles: list[dict]) -> dict | None:
    """优先中文（AI 字幕 > CC 简体 > 繁体），其次英文，最后任意一种。"""
    usable = [s for s in subtitles if s.get("url")]
    if not usable:
        return None
    order = ["ai-zh", "zh-CN", "zh-Hans", "zh", "zh-Hant", "ai-en", "en-US", "en"]
    for lan in order:
        for s in usable:
            if s.get("lan") == lan:
                return s
    for s in usable:
        if str(s.get("lan", "")).startswith("zh"):
            return s
    return usable[0]


def _sample_lines(lines: list[dict], budget: int) -> tuple[str, int]:
    """把字幕行拼成带时间戳的文本；超出预算时按行均匀抽样，保留全片覆盖。"""
    def render(items):
        return "\n".join(f"[{int(x['from_s']) // 60:02d}:{int(x['from_s']) % 60:02d}] {x['content']}" for x in items)

    text = render(lines)
    if len(text) <= budget:
        return text, len(lines)
    ratio = budget / len(text)
    step = max(1, int(1 / ratio))
    sampled = lines[::step]
    return render(sampled), len(sampled)


def build_subtitle_summary(work_pk: int, model: str | None = None, refresh: bool = False) -> dict:
    """基于字幕生成「视频内容总结」并缓存到 works.extra.summary。

    返回 {"ok": bool, "text", "points", "highlights", ...} 或 {"ok": False, "reason"}；
    字幕缺失 / 未配置 LLM / 调用失败都以 ok=False 返回，前端直接展示原因。
    """
    from ..db import session_scope
    from ..models import Work
    from .llm import LLMNotConfigured, chat, llm_available
    from .trace import TraceRecorder, finish_run, new_run_id, start_run

    settings = get_settings()
    with session_scope() as session:
        work = session.get(Work, work_pk)
        if work is None:
            raise LookupError("作品不存在")
        extra = dict(work.extra or {})
        cached = extra.get("summary") or {}
        if not refresh and cached.get("ok") and cached.get("text"):
            return cached
        bvid, cid, raw = work.work_id, _work_cid(work.raw or {}), dict(work.raw or {})
        title, desc = work.title, (work.desc or "")[:200]
        player = (extra.get("profile") or {}).get("player")

    run_id = new_run_id("summary")
    start_run(run_id, "summary")
    recorder = TraceRecorder(run_id, settings.data_dir, "summary")
    result: dict
    adapter = BilibiliAdapter(settings.bili_rate_seconds, data_dir=settings.data_dir)
    try:
        refreshed_player = False
        if player is None:
            node = recorder.begin("bilibili.fetch_player_meta", kind="adapter", attrs={"endpoint": "x/player/wbi/v2", "bvid": bvid, "cid": cid})
            player = adapter.fetch_player_meta(bvid, cid) if cid else {}
            recorder.end(node, detail=f"字幕 {len(player.get('subtitles') or [])} 种", attrs={"requests": adapter.requests})
        subtitle = pick_subtitle(player.get("subtitles") or [])
        if not subtitle:
            result = {"ok": False, "reason": "该视频没有可用字幕（B 站未提供 CC / AI 字幕），无法基于字幕生成内容总结"}
            recorder.finish("skipped", note=result["reason"])
        else:
            # 字幕 URL 带 auth_key 时效签名（缓存超过数小时会 403）：过期就先重拉播放器元信息，
            # 再按语言顺序逐个尝试，某个字幕链接失效不会直接导致整次总结失败。
            candidates = [subtitle]
            ordered = [s for s in (player.get("subtitles") or []) if s.get("url")]
            for preferred in ("ai-zh", "zh-CN", "zh-Hans", "zh-Hant", "zh-HK", "ai-en"):
                for s in ordered:
                    if s.get("lan") == preferred and s not in candidates:
                        candidates.append(s)
            lines: list[dict] = []
            last_err: Exception | None = None
            for idx, cand in enumerate(candidates[:7]):
                node = recorder.begin("bilibili.fetch_subtitle", kind="adapter", attrs={"endpoint": cand["url"].split("?")[0][:80], "lan": cand.get("lan"), "lan_doc": cand.get("lan_doc"), "ai": cand.get("ai")})
                try:
                    lines = adapter.fetch_subtitle(cand["url"])
                    text, used = _sample_lines(lines, SUMMARY_CHAR_BUDGET)
                    recorder.end(node, detail=f"{len(lines)} 行字幕 · 送入 {used} 行 / {len(text)} 字", attrs={"requests": adapter.requests, "lines": len(lines), "chars": len(text)})
                    subtitle = cand
                    break
                except AdapterError as exc:
                    last_err = exc
                    recorder.end(node, status="failed", detail=exc.message[:160])
                    if idx == 0 and "HTTP 403" in exc.message and not refresh:
                        # auth_key 过期：强制刷新播放器元信息，用新签名重试
                        try:
                            player = adapter.fetch_player_meta(bvid, cid)
                            refreshed_player = True
                            fresh = pick_subtitle(player.get("subtitles") or [])
                            if fresh:
                                ordered = player.get("subtitles") or []
                                candidates = [fresh] + [s for s in ordered if s.get("lan") == fresh.get("lan") and s != fresh]
                        except AdapterError:
                            pass
            if not lines:
                result = {"ok": False, "reason": f"字幕下载失败：{last_err.message[:120] if last_err else '无可用字幕'}"}
                recorder.finish("failed", note=result["reason"][:300])
                raise _SummaryHandled()

            if not llm_available(settings):
                result = {"ok": False, "reason": "未配置 LLM（.env 的 VID_INSIGHTS_LLM_* 三项），无法生成内容总结", "subtitle_chars": len(text)}
                recorder.finish("skipped", note=result["reason"])
            else:
                node_llm = recorder.begin("llm.summary", kind="llm", attrs={"model": model or settings.llm_model, "chars": len(text)})
                try:
                    raw_text, usage = chat(
                        settings,
                        [
                            {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
                            {"role": "user", "content": f"视频标题：{title}\n简介：{desc}\n\n字幕：\n{text}"},
                        ],
                        max_tokens=1200,
                        model=model,
                    )
                    match = re.search(r"\{.*\}", raw_text or "", re.DOTALL)
                    data = json.loads(match.group(0)) if match else {}
                    result = {
                        "ok": True,
                        "text": str(data.get("summary") or "").strip(),
                        "points": [str(x).strip() for x in (data.get("points") or []) if str(x).strip()],
                        "highlights": [
                            {"time": str(h.get("time") or ""), "content": str(h.get("content") or "").strip()}
                            for h in (data.get("highlights") or [])
                            if isinstance(h, dict) and h.get("content")
                        ],
                        "model": model or settings.llm_model,
                        "subtitle_lan": subtitle.get("lan_doc") or subtitle.get("lan") or "",
                        "subtitle_lines": len(lines),
                        "chars": len(text),
                        "generated_at": _utcnow().isoformat(),
                    }
                    recorder.end(node_llm, detail=f"{usage.get('total_tokens', 0)} tokens", tokens_in=usage.get("prompt_tokens", 0), tokens_out=usage.get("completion_tokens", 0))
                    recorder.finish("ok", note=f"《{title[:24]}》· 字幕摘要 {len(text)} 字 · {usage.get('total_tokens', 0)} tokens")
                except LLMNotConfigured as exc:
                    recorder.end(node_llm, status="skipped", detail=str(exc)[:160])
                    result = {"ok": False, "reason": str(exc)}
                    recorder.finish("skipped", note=str(exc)[:200])
                except Exception as exc:  # JSON 解析失败 / 服务不可用：都作为「生成失败」反馈，不炸接口
                    recorder.end(node_llm, status="failed", detail=str(exc)[:160])
                    result = {"ok": False, "reason": f"LLM 生成失败：{str(exc)[:160]}"}
                    recorder.finish("failed", note=str(exc)[:300])
    except AdapterError as exc:
        result = {"ok": False, "reason": f"字幕获取失败：{exc.message[:160]}"}
        recorder.finish("failed", note=str(exc)[:300])
    except _SummaryHandled:
        pass
    finally:
        adapter.close()
    if refreshed_player:
        with session_scope() as session:
            work = session.get(Work, work_pk)
            if work is not None:
                extra = dict(work.extra or {})
                p = dict(extra.get("profile") or {})
                p["player"] = player
                extra["profile"] = p
                work.extra = extra
    if result is None:  # pragma: no cover
        result = {"ok": False, "reason": "未知错误"}

    with session_scope() as session:
        work = session.get(Work, work_pk)
        if work is not None:
            extra = dict(work.extra or {})
            extra["summary"] = result
            work.extra = extra
    finish_run(run_id, "ok" if result.get("ok") else "skipped", tokens_in=recorder.tokens_in, tokens_out=recorder.tokens_out, note=("字幕摘要" if result.get("ok") else result.get("reason", ""))[:120])
    return result
