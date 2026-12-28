"""报告流水线：读取库内数据 → 清洗 → 主题归纳（LLM 优先，规则兜底）→ 引用核验 → MD/HTML 落盘。"""

from __future__ import annotations

from collections import Counter
from datetime import timezone
from pathlib import Path

from sqlalchemy import select
from jinja2 import Template

from ..db import session_scope
from ..models import AnalysisReport, Comment, Danmaku, IngestCoverage, Work, WorkMetricsSnapshot
from ..settings import get_settings
from . import charts, cluster, llm, sentiment
from .clean import clean_comments
from .trace import TraceRecorder, finish_run, new_run_id, start_run

SENTIMENT_LABEL = {1: "正面", 0: "中性", -1: "负面"}
ALERT_NEGATIVE_RATIO = 0.30  # 负面占比预警阈值


def _local_dt_str(value) -> str:
    """SQLite 丢时区：读回的裸 datetime 按 UTC 补标记后转本地时间（与 API _local_dt 同口径）。

    报告的「采集时间 / 指标快照」此前直接 isoformat 输出 UTC，比面板快照显示晚 8 小时。
    """
    if value is None:
        return ""
    dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return dt.astimezone().strftime("%Y-%m-%d %H:%M")


def _snapshot_row(s: WorkMetricsSnapshot) -> dict:
    """指标快照 → 可 JSON 序列化的 dict（报告与前端共用）。"""
    return {
        "snap_date": s.snap_date.isoformat() if s.snap_date else "",
        "snap_time": _local_dt_str(s.snap_time),
        "play": s.play,
        "reply": s.reply,
        "danmaku_count": s.danmaku_count,
        "like": s.like,
        "favorite": s.favorite,
        "coin": s.coin,
        "share": s.share,
    }


def _mmss(sec: int) -> str:
    sec = max(0, int(sec or 0))
    return f"{sec // 60}:{sec % 60:02d}"


def _load_work_data(work_pk: int) -> dict:
    with session_scope() as session:
        work = session.get(Work, work_pk)
        if work is None:
            raise ValueError(f"作品不存在（pk={work_pk}），请先执行采集")
        comment_rows = (
            session.execute(select(Comment).where(Comment.work_fk == work_pk).order_by(Comment.like_count.desc()))
            .scalars()
            .all()
        )
        danmaku_rows = session.execute(select(Danmaku).where(Danmaku.work_fk == work_pk)).scalars().all()
        snaps = (
            session.execute(
                select(WorkMetricsSnapshot)
                .where(WorkMetricsSnapshot.work_fk == work_pk)
                .order_by(WorkMetricsSnapshot.snap_date.asc(), WorkMetricsSnapshot.id.asc())
            )
            .scalars()
            .all()
        )
        cov = (
            session.execute(
                select(IngestCoverage).where(IngestCoverage.work_fk == work_pk).order_by(IngestCoverage.id.desc())
            )
            .scalars()
            .first()
        )
        snapshots = [_snapshot_row(s) for s in snaps]
        snapshot = snapshots[-1] if snapshots else None
        coverage = None
        if cov is not None:
            coverage = {
                "run_id": cov.run_id,
                "snap_time": _local_dt_str(cov.snap_time),
                "requested": cov.requested,
                "fetched": cov.fetched,
                "top_level": cov.top_level,
                "replies": cov.replies,
                "server_total": cov.server_total,
                "coverage": cov.coverage,
                "coverage_ratio": cov.coverage_ratio,
                "capped": bool(cov.capped),
                "auth": cov.auth,
                "stop_reason": getattr(cov, "stop_reason", "") or "",
                "note": cov.note,
            }
        # —— 视频侧上下文：简介 / 标签 / 章节 / 作者 / 字幕摘要（采集在 works.extra 与 works.desc）——
        # 这些数据原本只在分析面板展示；报告把它们带进来，避免「完整报告」只剩评论区。
        extra = work.extra if isinstance(work.extra, dict) else {}
        profile = extra.get("profile") or {}
        player = profile.get("player") or {}
        author_profile = profile.get("author") or {}
        chapters = []
        for v in player.get("view_points") or []:
            if not isinstance(v, dict):
                continue
            try:
                start = max(0, int(v.get("from_s") or 0))
                end = max(start, int(v.get("to_s") or 0))
            except (TypeError, ValueError):
                continue
            content = str(v.get("content") or "").strip()
            if content or end > start:
                chapters.append({"from_s": start, "to_s": end, "content": content})
        tags = [str(t.get("name")) for t in (profile.get("tags") or []) if isinstance(t, dict) and t.get("name")]
        content_summary = content_summary_from_extra(extra)
        return {
            "work": {
                "platform": work.platform,
                "work_id": work.work_id,
                "title": work.title,
                "author_name": work.author_name,
                "duration_s": work.duration_s,
                "published_at": work.published_at.isoformat() if work.published_at else "",
                "desc": (work.desc or "").strip(),
                "tags": tags,
                "chapters": chapters,
                "author_profile": {
                    "follower": author_profile.get("follower"),
                    "official_title": author_profile.get("official_title") or "",
                    "sign": author_profile.get("sign") or "",
                },
                "content_summary": content_summary,
            },
            "comments": [
                {
                    "comment_id": c.comment_id,
                    "parent_comment_id": c.parent_comment_id,
                    "author_name": c.author_name,
                    "content": c.content,
                    "like_count": c.like_count,
                    "reply_count": c.reply_count,
                    "published_at": c.published_at,
                    "sentiment": sentiment.classify(c.content)[0],
                }
                for c in comment_rows
            ],
            "danmaku": [{"offset_ms": d.offset_ms, "content": d.content} for d in danmaku_rows],
            "snapshot": snapshot,
            "snapshots": snapshots,
            "coverage": coverage,
        }


def content_summary_from_extra(extra: dict | None) -> dict | None:
    """从作品 extra 中提取字幕 LLM 摘要 / B 站官方 AI 总结，供报告生成和旧报告回填共用。"""
    extra = extra if isinstance(extra, dict) else {}
    sub = extra.get("summary") or {}
    if isinstance(sub, dict) and sub.get("ok") and sub.get("text"):
        return {
            "source": "字幕摘要 · LLM",
            "text": str(sub.get("text") or ""),
            "points": [str(x) for x in (sub.get("points") or []) if str(x).strip()],
            "highlights": [
                {"time": str(h.get("time") or ""), "content": str(h.get("content") or "")}
                for h in (sub.get("highlights") or []) if isinstance(h, dict) and h.get("content")
            ],
            "subtitle_lines": sub.get("subtitle_lines"),
            "generated_at": sub.get("generated_at") or "",
        }
    ai = (extra.get("profile") or {}).get("ai_conclusion") or {}
    if isinstance(ai, dict) and ai.get("summary"):
        return {
            "source": "B 站官方 AI 总结",
            "text": str(ai.get("summary") or ""),
            "points": [],
            "highlights": [
                {"time": _mmss(int(o.get("timestamp") or 0)), "content": str(o.get("title") or "")}
                for o in (ai.get("outline") or []) if isinstance(o, dict) and o.get("title")
            ],
            "subtitle_lines": None,
            "generated_at": "",
        }
    return None


def _build_video_context(work: dict, danmaku: list[dict], danmaku_peak_s: int | None = None) -> dict:
    """视频内容侧上下文：简介 / 标签 / 章节 / 作者 / 字幕摘要，并把弹幕热度映射到章节。

    视频侧事实只用于给观众反馈提供语境，不能当作观众观点，也不能据此做质量评分。
    """
    chapters_meta = list(work.get("chapters") or [])
    total_dm = len(danmaku or [])
    total_dur = int(work.get("duration_s") or 0)
    chapters: list[dict] = []
    for i, ch in enumerate(chapters_meta):
        start = int(ch.get("from_s") or 0)
        end = int(ch.get("to_s") or 0)
        last = i == len(chapters_meta) - 1
        if end <= start:
            nxt = chapters_meta[i + 1].get("from_s") if i + 1 < len(chapters_meta) else total_dur
            end = int(nxt or total_dur or start)
        lo, hi = start * 1000, end * 1000
        if last:
            count = sum(1 for d in danmaku if int(d.get("offset_ms") or 0) >= lo)
        else:
            count = sum(1 for d in danmaku if lo <= int(d.get("offset_ms") or 0) < hi)
        span_min = max((end - start) / 60, 0.1)
        chapters.append({
            "index": i + 1,
            "content": str(ch.get("content") or f"第 {i + 1} 段"),
            "from_s": start,
            "to_s": end,
            "from": _mmss(start),
            "to": _mmss(end),
            "duration_s": max(end - start, 0),
            "danmaku_count": count,
            "danmaku_share": round(count / total_dm * 100, 1) if total_dm else 0.0,
            "danmaku_per_min": round(count / span_min, 1),
            "is_peak": False,
        })
    peak_chapter = None
    if chapters and any(c["danmaku_count"] for c in chapters):
        top = max(chapters, key=lambda c: c["danmaku_count"])
        top["is_peak"] = True
        peak_chapter = {"index": top["index"], "content": top["content"], "from": top["from"], "to": top["to"],
                        "danmaku_count": top["danmaku_count"], "danmaku_share": top["danmaku_share"]}
    peak_moment = None
    if danmaku_peak_s is not None and chapters:
        for c in chapters:
            if c["from_s"] <= int(danmaku_peak_s) < c["to_s"] or (c is chapters[-1] and int(danmaku_peak_s) >= c["to_s"]):
                peak_moment = {"index": c["index"], "content": c["content"], "from": c["from"],
                               "time": _mmss(int(danmaku_peak_s))}
                break
    return {
        "description": work.get("desc") or "",
        "tags": work.get("tags") or [],
        "chapters": chapters,
        "author": work.get("author_profile") or {},
        "content_summary": work.get("content_summary"),
        "peak_chapter": peak_chapter,
        "peak_moment": peak_moment,
    }


_PERF_KEYS = ("play", "like", "coin", "favorite", "share", "danmaku_count", "reply")


def _build_performance(snapshots: list[dict]) -> dict:
    """传播表现：最新指标快照、派生互动率，以及相对上一快照的变化。

    只有同一作品存在多次快照时才给出变化；单次快照只能说「截至该时点」。
    """
    if not snapshots:
        return {}
    latest = snapshots[-1]
    prev = snapshots[-2] if len(snapshots) > 1 else None
    play = int(latest.get("play") or 0)
    metrics = {k: int(latest.get(k) or 0) for k in _PERF_KEYS}
    rates: dict = {}
    if play:
        for k in ("like", "coin", "favorite", "share"):
            rates[k] = round(metrics[k] / play * 100, 2)
        rates["engagement"] = round(sum(metrics[k] for k in ("like", "coin", "favorite", "share")) / play * 100, 2)
    growth = None
    if prev is not None:
        delta = {k: metrics[k] - int(prev.get(k) or 0) for k in _PERF_KEYS}
        pct = {}
        for k in _PERF_KEYS:
            base = int(prev.get(k) or 0)
            pct[k] = round(delta[k] / base * 100, 1) if base else None
        labels = {"play": "播放", "like": "点赞", "coin": "投币", "favorite": "收藏",
                  "share": "分享", "danmaku_count": "弹幕", "reply": "评论"}
        parts = []
        for k in _PERF_KEYS:
            parts.append(f"{labels[k]} {delta[k]:+,}" + (f"（{pct[k]:+.1f}%）" if pct[k] is not None else ""))
        growth = {"since": prev.get("snap_time") or prev.get("snap_date") or "",
                  "delta": delta, "pct": pct, "parts": parts}
    return {
        "snap_time": latest.get("snap_time") or latest.get("snap_date") or "",
        "metrics": metrics,
        "rates": rates,
        "prev": prev,
        "growth": growth,
        "snapshots": len(snapshots),
    }


def _build_deep_insights(comments: list[dict], danmaku: list[dict]) -> dict:
    """文本洞察与讨论深度：从分析面板「深度洞察」迁移进报告（其余洞察仍留在原处）。

    只做规则计算，零 LLM 费用；复用 insights 模块的正则与词频工具，口径与面板一致。
    """
    from .insights import EMOTE_RE, QUESTION_RE
    from .cluster import _top_words

    total_c = len(comments)
    all_text = [c["content"] for c in comments] + [d["content"] for d in danmaku]
    questions = [c for c in comments if QUESTION_RE.search(c["content"])]
    text = {
        "top_words": _top_words(all_text, 20),
        "top_emotes": [{"name": k, "count": v} for k, v in Counter(m.group(1) for x in all_text for m in EMOTE_RE.finditer(x)).most_common(8)],
        "question_ratio": round(len(questions) / total_c * 100, 2) if total_c else 0.0,
        "top_questions": [
            {"content": c["content"][:80], "like_count": c["like_count"], "author_name": c["author_name"]}
            for c in sorted(questions, key=lambda x: -x["like_count"])[:5]
        ],
    }
    discussed = [c for c in comments if (c.get("reply_count") or 0) > 0]
    dist = {"0": 0, "1-5": 0, "6-20": 0, "20+": 0}
    for c in comments:
        n = c.get("reply_count") or 0
        dist["0" if n == 0 else "1-5" if n <= 5 else "6-20" if n <= 20 else "20+"] += 1
    discussion = {
        "avg_replies": round(sum(c.get("reply_count") or 0 for c in comments) / total_c, 2) if total_c else 0,
        "dist": dist,
        "top_discussed": [
            {"content": c["content"][:80], "author_name": c["author_name"], "reply_count": c["reply_count"], "like_count": c["like_count"]}
            for c in sorted(discussed, key=lambda x: -x["reply_count"])[:5]
        ],
    }
    # —— 负面评论专项分析：了解消极观众在吐槽什么 ——
    # 口径：规则词表判为负面的评论（与全报告情绪分布同一套分类器）；样本少时仅给清单，不做过度归纳。
    # 去重：同一作者发送高度相似的内容（求助刷屏/复述）只保留热度最高的一条。
    from .clean import _norm
    from difflib import SequenceMatcher

    negative = [c for c in comments if c["sentiment"] == -1]
    negative.sort(key=lambda x: -(x["like_count"] + (x.get("reply_count") or 0) * 2))
    deduped: list[dict] = []
    dedup_removed = 0
    for c in negative:
        content = c["content"]
        is_dup = False
        for kept in deduped:
            if kept["author_name"] == c["author_name"] and (
                _norm(kept["content"])[:40] == _norm(content)[:40]
                or SequenceMatcher(None, _norm(kept["content"]), _norm(content)).ratio() >= 0.8
            ):
                is_dup = True
                break
        if is_dup:
            dedup_removed += 1
            continue
        deduped.append(c)
    negative = deduped
    neg_total = len(negative)
    neg_like = sum(c["like_count"] for c in negative)
    neg_replies = sum(c.get("reply_count") or 0 for c in negative)
    from .sentiment import NEGATIVE_WORDS
    neg_hits: Counter[str] = Counter()
    for c in negative:
        text_low = c["content"]
        for w in NEGATIVE_WORDS:
            if w in text_low:
                neg_hits[w] += 1
    neg_words = _top_words([c["content"] for c in negative], n=12) if neg_total else []
    # 按关注点分组：给消极反馈一个粗分类，帮助判断吐槽集中在哪类问题上
    NEG_TOPICS: list[tuple[str, list[str]]] = [
        ("内容与信息", ["无聊", "水", "冗长", "废话", "拖沓", "拖", "没意思", "看不懂", "听不懂", "糊涂", "混乱"]),
        ("节奏与时长", ["慢", "急", "拖", "拖沓", "太长"]),
        ("画质与制作", ["糊", "模糊", "卡", "卡顿", "闪退", "报错", "难看", "难听"]),
        ("创作者表现", ["尴尬", "尬", "无语", "烦", "讨厌", "恶心", "下头", "反感"]),
        ("广告与恰饭", ["广告", "恰饭", "割", "骗", "坑", "标题党", "退钱", "摆烂", "敷衍"]),
        ("观感与情绪", ["失望", "难受", "不适", "离谱", "迷惑", "槽点", "吐槽", "拉胯", "差", "烂", "垃圾"]),
    ]
    topic_rows: list[dict] = []
    for name, keys in NEG_TOPICS:
        items = [c for c in negative if any(k in c["content"] for k in keys)]
        if items:
            topic_rows.append({
                "name": name,
                "count": len(items),
                "share": round(len(items) / neg_total * 100, 1) if neg_total else 0.0,
                "top_likes": max(c["like_count"] for c in items),
            })
    topic_rows.sort(key=lambda r: -r["count"])
    # 负面弹幕：弹幕更情绪化，单独归入（前端用橙色区分，不与评论混排）
    neg_danmaku_all = [d for d in danmaku if sentiment.classify(d["content"])[0] == -1]
    neg_dm_deduped: list[dict] = []
    for d in neg_danmaku_all:
        n = _norm(d["content"])
        if n and not any(_norm(k["content"])[:30] == n[:30] for k in neg_dm_deduped):
            neg_dm_deduped.append(d)
    neg_dm = sorted(neg_dm_deduped, key=lambda x: -(x.get("offset_ms") or 0))[:20]
    neg_dm_hits: Counter[str] = Counter()
    for d in neg_dm:
        for w in NEGATIVE_WORDS:
            if w in d["content"]:
                neg_dm_hits[w] += 1
    negative_analysis = {
        "count": neg_total,
        "share": round(neg_total / total_c * 100, 2) if total_c else 0.0,
        "total_likes": neg_like,
        "total_replies": neg_replies,
        "dedup_removed": dedup_removed,
        "top_words": neg_words,
        "hit_words": [{"word": w, "count": n} for w, n in neg_hits.most_common(10)],
        "topics": topic_rows,
        "comments": [
            {
                "comment_id": c["comment_id"],
                "author_name": c["author_name"],
                "content": c["content"],
                "like_count": c["like_count"],
                "reply_count": c.get("reply_count") or 0,
                "hits": [w for w in NEGATIVE_WORDS if w in c["content"]],
            }
            for c in negative[:20]
        ],
        "danmaku": {
            "count": len(neg_danmaku_all),
            "list": [
                {"content": d["content"], "offset_ms": d.get("offset_ms") or 0, "hits": [w for w in NEGATIVE_WORDS if w in d["content"]]}
                for d in neg_dm
            ],
            "hit_words": [{"word": w, "count": n} for w, n in neg_dm_hits.most_common(8)],
        },
    }
    return {"text": text, "discussion": discussion, "negative": negative_analysis}


def _danmaku_distribution(danmaku: list[dict], duration_s: int, buckets: int = 10) -> list[dict]:
    if not danmaku or duration_s <= 0:
        return []
    edges = [i * duration_s * 1000 // buckets for i in range(buckets + 1)]
    counts = [0] * buckets
    for d in danmaku:
        for i in range(buckets):
            if edges[i] <= d["offset_ms"] < edges[i + 1] or (i == buckets - 1 and d["offset_ms"] >= edges[-1]):
                counts[i] += 1
                break
    return [{"range": f"{i * 10}-{(i + 1) * 10}%", "count": counts[i]} for i in range(buckets)]


def _verify_citations(themes: list[dict], valid: dict[str, str]) -> tuple[list[dict], int, int]:
    """引用核验（报告扣紧的关键一步）：每条引用必须命中库内真实评论。

    - 先按 comment_id 精确匹配；
    - 再按正文前 24 字做兜底匹配（模型可能改写 id 但保留原话）；
    - 两者都不中则剔除，并计入 dropped。
    返回 (themes, dropped, verified)。
    """
    content_index: dict[str, str] = {}
    for cid, content in valid.items():
        key = (content or "").strip()[:24]
        if key:
            content_index.setdefault(key, cid)
    dropped = 0
    verified = 0
    for theme in themes:
        kept = []
        for c in theme.get("comments", []):
            cid = c.get("comment_id")
            if cid in valid:
                kept.append(c)
                verified += 1
                continue
            probe = (c.get("content") or "").strip()[:24]
            if probe and probe in content_index:
                c["comment_id"] = content_index[probe]
                kept.append(c)
                verified += 1
            else:
                dropped += 1
        theme["comments"] = kept
    return [t for t in themes if t.get("summary") or t.get("comments")], dropped, verified


def _build_data_coverage(comments: list[dict], danmaku: list[dict], snapshot: dict | None, coverage: dict | None) -> dict:
    """统一口径：本次报告基于多少评论、占全站多少、采集方式与时间。"""
    total = len(comments)
    top_level = sum(1 for c in comments if not c.get("parent_comment_id"))
    replies = total - top_level
    server_total = 0
    if coverage and coverage.get("server_total"):
        server_total = int(coverage["server_total"])
    elif snapshot and snapshot.get("reply"):
        server_total = int(snapshot["reply"])
    ratio = None
    if server_total:
        ratio = round(total / server_total * 100, 1)
    auth = (coverage or {}).get("auth") or "unknown"
    capped = bool((coverage or {}).get("capped"))
    # 平台计数（cursor.all_count）包含被折叠/仅 App 可见/已过滤的评论，分页接口只能枚举出其中一部分。
    # 因此把「平台计数」与「接口实际可枚举」分开披露，差额单列为 unreachable。
    platform_total = server_total
    enumerable = total
    unreachable = max(0, platform_total - enumerable) if platform_total else 0
    stop_reason = (coverage or {}).get("stop_reason") or ""
    # 完整度分级：以「接口可枚举量」为基准（无法枚举的部分不是采集失败）
    # 可枚举比例 = 实采 / (实采 + 不可达)；同时记录是否被平台提前截断
    enum_ratio = round(enumerable / max(enumerable + unreachable, 1) * 100, 1) if platform_total else None
    if not platform_total:
        level, label = "unknown", "未知（未拿到平台计数）"
    elif capped:
        level, label = "insufficient", "严重不足（平台提前截断）"
    elif stop_reason == "empty_page" and unreachable > 0 and enumerable >= 20:
        # 分页翻到空页而平台计数更大：接口可枚举的就这么多，差额是平台折叠/仅 App 可见/已过滤
        level, label = "complete", "已取全接口可枚举的评论（有平台折叠差额）"
    elif enum_ratio is not None and enum_ratio >= 95:
        level, label = "complete", "已取全接口可枚举的评论"
    elif enum_ratio is not None and enum_ratio >= 70:
        level, label = "partial", "基本取全（少量被平台折叠）"
    elif enum_ratio is not None and enum_ratio >= 30:
        level, label = "partial", "部分覆盖"
    else:
        level, label = "insufficient", "严重不足"
    warnings: list[str] = []
    if capped:
        warnings.append("平台对未登录/匿名请求提前截断，评论远少于平台计数，结论代表性有限")
    elif auth == "anonymous":
        warnings.append("本次为匿名采集（每页仅 3 条上限），建议扫码登录后重采")
    if unreachable > 0 and not capped:
        warnings.append(
            f"平台计数 {platform_total} 条，分页接口实际只可枚举 {enumerable} 条（差额 {unreachable} 条为平台折叠/仅 App 可见/已过滤的评论，"
            "接口本身取不到，不代表漏采）；报告基于全部可枚举评论生成，结论代表可见评论区的意见"
        )
    sample_time = (coverage or {}).get("snap_time") or (snapshot or {}).get("snap_time") or ""
    return {
        "fetched_total": total,
        "top_level": top_level,
        "replies": replies,
        "platform_total": platform_total,
        "enumerable": enumerable,
        "unreachable": unreachable,
        "server_total": platform_total,
        "coverage_ratio": round(enumerable / platform_total * 100, 1) if platform_total else None,
        "enumerable_ratio": enum_ratio,
        "coverage": (coverage or {}).get("coverage") or "unknown",
        "stop_reason": stop_reason,
        "level": level,
        "level_label": label,
        "auth": auth,
        "capped": capped,
        "danmaku_count": len(danmaku),
        "snap_time": sample_time,
        "warnings": warnings,
    }


def _analysis_stats(cleaned: list[dict], comments: list[dict], danmaku: list[dict], snapshot: dict | None, duration_s: int = 0) -> dict:
    """数据分析能力：讨论面分布、评论时间分布、互动率、弹幕峰值。"""
    out: dict = {}
    try:
        out["aspect_breakdown"] = cluster.bucket_stats(cleaned)
    except Exception:
        out["aspect_breakdown"] = []
    # 评论按小时/天分布（用 published_at，缺失则跳过）
    by_day: dict[str, int] = {}
    for c in comments:
        ts = c.get("published_at")
        if ts is None:
            continue
        try:
            key = ts.strftime("%Y-%m-%d")
        except Exception:
            key = str(ts)[:10]
        by_day[key] = by_day.get(key, 0) + 1
    out["comment_volume_by_day"] = [{"date": k, "count": v} for k, v in sorted(by_day.items())[-14:]]
    # 互动率：赞/币/藏/转 合计占播放比
    rate = None
    if snapshot and snapshot.get("play"):
        eng = (snapshot.get("like", 0) + snapshot.get("coin", 0) + snapshot.get("favorite", 0) + snapshot.get("share", 0))
        rate = round(eng / snapshot["play"] * 100, 2)
    out["engagement_rate"] = rate
    # 弹幕时间轴（10 秒窗口密度 + 峰值，借鉴 YouTube「Most Replayed」时间轴热区）
    timeline = []
    if danmaku and duration_s > 0:
        win = 10_000
        slots = max(1, (duration_s * 1000) // win + 1)
        counts = [0] * slots
        for d in danmaku:
            i = min(slots - 1, max(0, int(d["offset_ms"]) // win))
            counts[i] += 1
        peak = max(counts) or 1
        for i, c in enumerate(counts):
            s0 = i * 10
            timeline.append({"start_s": s0, "count": c, "level": round(c / peak * 100, 1)})
        out["danmaku_timeline"] = timeline
        out["danmaku_peak_s"] = counts.index(max(counts)) * 10
    else:
        out["danmaku_timeline"] = []
        out["danmaku_peak_s"] = None
    return out


def _sentiment_counts(texts: list[str]) -> dict:
    counts = {"pos": 0, "neu": 0, "neg": 0}
    for t in texts:
        label, _ = sentiment.classify(t)
        counts["pos" if label == 1 else "neg" if label == -1 else "neu"] += 1
    return counts


def _render_markdown(work: dict, stats: dict, themes: list[dict], overall: str, run_id: str) -> str:
    cov = stats.get("data_coverage") or {}
    sample = stats.get("sample") or {}
    vc = stats.get("video_context") or {}
    perf = stats.get("performance") or {}
    numerals = iter("一二三四五六七八九十")

    def sec(title: str) -> str:
        return f"## {next(numerals)}、{title}"

    lines = [
        f"# 视频反馈分析报告：《{work['title']}》",
        "",
        f"- 平台：{work['platform']}　UP主：{work['author_name']}　发布：{work['published_at'][:10] or '未知'}　时长：{work['duration_s']} 秒",
        f"- 考虑评论 {stats['cleaned_count']} 条（原始 {stats['raw_count']} 条，合并重复/刷屏 {stats['merged_duplicates']} 条）",
        f"- 情绪分布：正面 {stats['pos_ratio']}%　中性 {stats['neutral_ratio']}%　负面 {stats['neg_ratio']}%",
        "",
        "## 数据来源与口径（必读）",
        "",
        f"- 采集方式：{'登录态' if cov.get('auth') == 'login' else ('匿名（受限）' if cov.get('auth') == 'anonymous' else '未知')}"
        f"　采集时间：{(cov.get('snap_time') or '未知')[:19].replace('T', ' ')}",
        f"- 评论：一级 {cov.get('top_level', 0)} 条 + 楼中楼 {cov.get('replies', 0)} 条 = **{cov.get('fetched_total', 0)} 条**"
        f"　平台计数 **{cov.get('platform_total', 0)} 条**　接口可枚举 **{cov.get('enumerable', 0)} 条**"
        f"　差额 {cov.get('unreachable', 0)} 条"
        + (f"　覆盖率 {cov.get('coverage_ratio', '—')}%（{cov.get('level_label', '未知')}）" if cov.get("platform_total") else "　平台未提供计数"),
        f"- 弹幕：{cov.get('danmaku_count', 0)} 条（采样上限内）",
        f"- 主题归纳样本：{sample.get('desc', '—')}",
    ]
    if stats.get("alert"):
        lines.append(f"> ⚠️ 预警：{stats['alert']}")
    # —— 视频内容侧（把简介 / 标签 / 章节 / 字幕摘要带进报告）——
    has_vc = bool(vc.get("description") or vc.get("tags") or vc.get("chapters") or vc.get("content_summary") or overall)
    if has_vc:
        lines += ["", sec("视频内容概览（内容侧）"), ""]
        if vc.get("description"):
            lines += [f"**视频简介**：{vc['description'][:800]}", ""]
        if overall:
            lines += [f"**总体结论（LLM）**：{overall}", ""]
        if vc.get("tags"):
            lines.append(f"- 标签：{'、'.join(vc['tags'])}")
        author = vc.get("author") or {}
        if author.get("follower") is not None or author.get("official_title"):
            bits = []
            if author.get("follower") is not None:
                bits.append(f"粉丝 {int(author['follower']):,}")
            if author.get("official_title"):
                bits.append(str(author["official_title"]))
            lines.append(f"- UP主：{work['author_name']}（{' · '.join(bits)}）")
        summary = vc.get("content_summary")
        if summary:
            lines.append(f"- 视频内容摘要（{summary.get('source') or '摘要'}）：{summary.get('text') or ''}")
            for pt in summary.get("points") or []:
                lines.append(f"  - {pt}")
        chapters = vc.get("chapters") or []
        if chapters:
            lines += ["", "### 章节 × 弹幕热度", "",
                      "| 章节 | 时间段 | 弹幕 | 占弹幕 | 每分钟 |", "| --- | --- | --- | --- | --- |"]
            for c in chapters:
                title = str(c.get("content") or "").replace("|", "\\|")
                lines.append(
                    f"| {title}{' ★' if c.get('is_peak') else ''} | {c.get('from')}–{c.get('to')} | "
                    f"{c.get('danmaku_count')} | {c.get('danmaku_share')}% | {c.get('danmaku_per_min')} |"
                )
            lines.append("")
            lines.append("- ★ 为弹幕最密集的章节（按条数）。章节热度只反映弹幕注意力，不等于质量评价。")
            pm = vc.get("peak_moment")
            if pm:
                lines.append(f"- 弹幕峰值时刻 {pm.get('time')} 落在章节「{pm.get('content')}」。")
    # —— 传播表现（指标快照）——
    if perf.get("metrics"):
        m = perf["metrics"]
        rates = perf.get("rates") or {}
        lines += ["", sec("传播表现（数据侧）"), ""]
        lines.append(
            f"- 播放 **{m['play']:,}**　点赞 {m['like']:,}　投币 {m['coin']:,}　收藏 {m['favorite']:,}　"
            f"分享 {m['share']:,}　弹幕 {m['danmaku_count']:,}　评论 {m['reply']:,}"
        )
        if rates:
            lines.append(
                f"- 互动率（赞+币+藏+转）/播放 **{rates.get('engagement', '—')}%**；"
                f"点赞率 {rates.get('like', '—')}%　投币率 {rates.get('coin', '—')}%　"
                f"收藏率 {rates.get('favorite', '—')}%　分享率 {rates.get('share', '—')}%"
            )
        lines.append("- 互动率 =（点赞+投币+收藏+分享）/ 播放。")
    lines += ["", sec("主题反馈"), ""]
    if not themes:
        lines.append("（评论不足，未形成主题）")
    total_refs = sum(len(t.get("comments") or []) for t in themes)
    lines.append(f"（{len(themes)} 个主题、{total_refs} 条代表引用；完整说明与引用见「主题分布」折叠）" if total_refs else "")
    lines.append("")
    if stats.get("aspect_breakdown"):
        lines += [sec("讨论面分布（按反馈维度）"), ""]
        lines.append("| 维度 | 条数 | 占比 | 正/中/负 | 高频词 |")
        lines.append("| --- | --- | --- | --- | --- |")
    for row in stats["aspect_breakdown"]:
        lines.append(
            f"| {row['name']} | {row['count']} | {row['share']}% | {row['pos']}/{row['neu']}/{row['neg']} | {'、'.join(row.get('top_words') or [])} |"
        )
        lines.append("")
    # —— 深度洞察（从分析面板迁移进报告：文本洞察 + 讨论深度）——
    # 高频词已在「讨论面分布/高频关键词」呈现，表情/梗并入「高频关键词」；这里只保留讨论深度与提问类评论。
    di = stats.get("deep_insights") or {}
    if di:
        text, ds = di.get("text") or {}, di.get("discussion") or {}
        lines += [sec("深度洞察（文本与讨论）"), ""]
        lines.append(f"- 讨论深度：平均每条评论 {ds.get('avg_replies', 0)} 条回复；分布 "
                     + "，".join(f"{k} 条回复 {v} 条" for k, v in (ds.get("dist") or {}).items()))
        for c in ds.get("top_discussed") or []:
            lines.append(f"  > 「{c['content']}」 —— {c['author_name']}（{c['reply_count']} 条回复，赞 {c['like_count']}）")
        if text.get("question_ratio") is not None:
            lines.append(f"- 提问类评论占比 {text.get('question_ratio')}%")
        for q in text.get("top_questions") or []:
            lines.append(f"  > 「{q['content']}」 —— {q['author_name']}（赞 {q['like_count']}）")
        lines.append("")
    lines += [sec("高赞评论 TOP5"), ""]
    for c in stats["top_comments"][:5]:
        lines.append(f"- 「{c['content']}」 —— {c['author_name']}（赞 {c['like_count']}，情绪 {SENTIMENT_LABEL.get(c['sentiment'], '中性')}）")
    # —— 负面评论专项分析 ——
    nega = ((stats.get("deep_insights") or {}).get("negative")) or {}
    if nega.get("count"):
        lines += ["", sec("负面反馈分析"), ""]
        ndm = nega.get("danmaku") or {}
        lines.append(f"- 负面评论 {nega['count']} 条（占评论 {nega.get('share')}%{('，已去重 ' + str(nega.get('dedup_removed')) + ' 条相似重复') if nega.get('dedup_removed') else ''}），累计获赞 {nega.get('total_likes', 0):,}" + (f"，累计回复 {nega.get('total_replies', 0):,}" if nega.get("total_replies") else "") + f"；负面弹幕 {ndm.get('count', 0)} 条")
        if nega.get("top_words"):
            lines.append(f"- 负面评论高频词：{'、'.join(nega['top_words'])}")
        if nega.get("hit_words"):
            lines.append("- 评论负面词命中：" + "、".join(f"{x['word']} ×{x['count']}" for x in nega["hit_words"]))
        if ndm.get("hit_words"):
            lines.append("- 弹幕负面词命中：" + "、".join(f"{x['word']} ×{x['count']}" for x in ndm["hit_words"]))
        for tp in nega.get("topics") or []:
            lines.append(f"- 吐槽关注点「{tp['name']}」：{tp['count']} 条（{tp['share']}%）" + (f"，最高赞 {tp['top_likes']:,}" if tp.get("top_likes") else ""))
        for c in (nega.get("comments") or [])[:20]:
            hits = f"，命中词：{'、'.join((c.get('hits') or [])[:4])}" if c.get("hits") else ""
            lines.append(f"  > [评论] 「{c['content'][:160]}」 —— {c['author_name']}（赞 {c['like_count']}" + (f"，{c['reply_count']} 条回复" if c.get("reply_count") else "") + f"{hits}）")
        for d in (ndm.get("items") or [])[:20]:
            mm, ss = divmod(int(d.get("offset_ms") or 0) // 1000, 60)
            hits = f"，命中词：{'、'.join((d.get('hits') or [])[:3])}" if d.get("hits") else ""
            lines.append(f"  > [弹幕 {mm}:{ss:02d}] 「{d['content'][:80]}」{hits}")
        lines.append("- 负面判定来自规则词表（与全报告情绪分布同一口径）；相似重复已合并；评论偏理性反馈，弹幕更情绪化。")
    if stats.get("danmaku_distribution"):
        lines += ["", sec("弹幕热度分布（按视频进度）"), ""]
        peak = max(d["count"] for d in stats["danmaku_distribution"]) or 1
        for d in stats["danmaku_distribution"]:
            bar = "█" * max(1, round(d["count"] / peak * 10))
            lines.append(f"- {d['range']}: {bar} {d['count']}")
    lines += ["", sec("局限与说明"), ""]
    lines.append("- 主题与总体结论由模型基于上述样本归纳，可能与全站真实分布存在偏差；代表性以引用原话为准，每条引用均可在库内按评论 ID 回溯。")
    lines.append(f"- 本次引用核验：{stats.get('citations_verified', 0)}/{stats.get('citations_total', 0)} 条通过，剔除无法回溯的引用 {stats.get('citations_dropped', 0)} 条。")
    lines.append("- 视频简介、标签、章节与 UP 主资料来自平台展示数据，指标为采样时点快照；视频侧信息只作背景，不构成质量评价或因果结论。未取得字幕时，内容侧仅覆盖简介、标签与章节。")
    lines.append("- 「深度洞察（文本与讨论）」由规则计算：高频词覆盖评论与弹幕（各取前 600 条按点赞排序的评论 + 全部已采弹幕），讨论深度基于楼中楼回复数统计；不含互动率、观众构成等其余面板洞察。")
    if work.get("platform") == "douyin":
        lines.append("- 抖音公开分享页链路仅提供作品元信息与互动计数（点赞/评论数/分享/收藏），评论内容与弹幕无公开数据源；本报告不含评论观点归纳，数据侧结论仅基于指标快照与视频上下文。")
    if cov.get("level") in ("partial", "insufficient", "unknown"):
        lines.append("- 数据覆盖不足时，报告结论仅代表已采样本，不应直接当作全站结论；建议登录后重采并重新生成报告。")
    lines += ["", "---", f"run_id: `{run_id}`　Trace: `data/traces/{run_id}.jsonl`", ""]
    return "\n".join(lines)


_HTML_TEMPLATE = Template("""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ work.title }} · 反馈分析报告</title>
<style>
:root{--paper:#f6f4ee;--surface:#fffefb;--ink:#1a1a1c;--ink2:#403f45;--muted:#77746c;--line:#e4e0d4;--line2:#d4cfc0;--accent:#1f6b58;--accent-ink:#134a3d;--accent-soft:#e2efe9;--pos:#1f8a5b;--neu:#b58a2b;--neg:#c0392b;--info:#2a6aa8;--paper2:#efece3}
*{box-sizing:border-box}
body{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Noto Sans CJK SC","Microsoft YaHei",system-ui,sans-serif;max-width:920px;margin:28px auto;padding:0 20px;color:var(--ink);line-height:1.7;background:var(--paper)}
h1{font-size:23px;margin-bottom:4px} h2{font-size:17px;border-bottom:1px solid var(--line);padding-bottom:6px;margin-top:34px;display:flex;align-items:center;gap:8px}
h2::before{content:"";width:4px;height:16px;border-radius:2px;background:var(--accent)}
.meta{color:var(--muted);font-size:13.5px;margin-top:0}
.page{background:var(--surface);border:1px solid var(--line);border-radius:16px;padding:26px 28px;box-shadow:0 1px 2px rgba(26,26,28,.04),0 6px 20px rgba(26,26,28,.045)}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(118px,1fr));gap:10px;margin:16px 0}
.cards.perf-cards{grid-template-columns:repeat(7,minmax(0,1fr))}
.cards.perf-rates{grid-template-columns:repeat(5,minmax(0,1fr))}
.cards.perf-cards,.cards.perf-rates{gap:1px;border:1px solid var(--line);border-radius:12px;background:var(--line);overflow:hidden}
.cards.perf-cards .card,.cards.perf-rates .card{border:0;border-radius:0;box-shadow:none;background:#fff}
.cards.perf-rates{margin-top:10px}
.cards.perf-rates .card b{font-size:17px}
.card{border:1px solid var(--line);border-radius:12px;padding:10px 12px;background:#fff}
.card b{font-size:20px;display:block;line-height:1.3;font-variant-numeric:tabular-nums}
.card span{font-size:12px;color:var(--muted)}
.pos{color:var(--pos)}.neg{color:var(--neg)}.neu{color:var(--neu)}
.chart-grid{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin:14px 0}
.chart-card{border:1px solid var(--line);border-radius:12px;padding:12px 14px;background:#fff;min-width:0}
.chart-card.wide{grid-column:1/-1}
.chart-title{font-size:12.5px;font-weight:600;color:var(--ink2);margin:0 0 8px;letter-spacing:.02em}
.chart-donut{display:flex;align-items:center;gap:14px;flex-wrap:wrap}
.chart-donut svg{flex:none}
.lg-col{display:flex;flex-direction:column;gap:5px;font-size:12.5px;color:var(--ink2);min-width:110px}
.lg{display:inline-flex;align-items:center;gap:6px}
.lg i{width:9px;height:9px;border-radius:2px;display:inline-block;flex:none}
.lg b{font-variant-numeric:tabular-nums}
.chart-cov{display:flex;flex-direction:column;gap:8px}
.covbar{display:flex;height:30px;border-radius:8px;overflow:hidden;background:var(--paper2);font-size:11.5px;color:#fff}
.covbar-seg{display:flex;align-items:center;justify-content:center;min-width:0;font-weight:600;font-variant-numeric:tabular-nums;overflow:hidden;white-space:nowrap}
.covbar-seg.enum{background:var(--accent)}
.covbar-seg.gap{background:repeating-linear-gradient(135deg,#c9c3b3 0 6px,#ded8c9 6px 12px);color:#5c574c}
.covbar-lg{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:12.5px;color:var(--ink2)}
.covbar-lg span{display:inline-flex;align-items:center;gap:6px}
.covbar-lg i{width:10px;height:10px;border-radius:2px;display:inline-block;flex:none}
.covbar-lg i.hatch{background:repeating-linear-gradient(135deg,#c9c3b3 0 4px,#ded8c9 4px 8px)}
.muted{color:var(--muted)}
.chart-hbars{display:flex;flex-direction:column;gap:7px}
.hbar-row{display:flex;align-items:center;gap:8px;font-size:12.5px;min-height:22px}
.hbar-rank{width:20px;flex:none;color:var(--muted);font-size:11px;font-variant-numeric:tabular-nums}
.hbar-label{flex:none;width:150px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--ink);font-weight:500}
.hbar-label.clip{width:240px;font-weight:400}
.hbar-track{flex:1;height:9px;border-radius:99px;background:var(--paper2);overflow:hidden;min-width:24px;display:flex}
.hbar-fill{height:100%;border-radius:99px;display:block;min-width:3px}
.hbar-track.stack{height:12px;border-radius:5px;gap:1px;background:transparent}
.stack-seg{height:100%;display:block;min-width:2px}
.hbar-val{flex:none;width:86px;text-align:right;color:var(--ink2);font-variant-numeric:tabular-nums;font-size:12px;white-space:nowrap}
.aspect .hbar-val{width:104px}
.hbar-words{flex:none;width:150px;color:var(--muted);font-size:11.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.aspect-chart .hbar-label{width:122px}
.stack-lg{margin-top:4px}
.chart-svg svg{display:block;width:100%;height:auto}
.chart-svg + .muted{font-size:12px;display:block;margin-top:2px}
.chart-timeline svg{display:block;width:100%;height:auto}
.kw-cloud{display:flex;flex-wrap:wrap;gap:8px}
.kw-chip{display:inline-flex;align-items:center;padding:4px 12px;border-radius:99px;background:var(--accent-soft);color:var(--accent-ink);border:1px solid var(--accent-line);font-size:12.5px;font-weight:500}
.chart-timeline{cursor:pointer}
.theme{border:1px solid var(--line);border-radius:12px;padding:12px 16px;margin:10px 0;background:#fff}
.theme h3{margin:0 0 4px;font-size:14.5px;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.theme p{margin:4px 0 8px}
details.theme-refs{margin:10px 0;padding:12px 16px;border:1px solid var(--line);border-radius:12px;background:#fff}
details.cell-expand-box summary{cursor:pointer;list-style:none}
details.cell-expand-box summary::-webkit-details-marker{display:none}
details.cell-expand-box summary .muted{color:var(--muted);font-size:11.5px}
details.cell-expand-box[open] summary{margin-bottom:6px}
details.cell-expand-box[open] summary .muted{display:none}
details.theme-refs summary{cursor:pointer;width:fit-content;font-size:13px;font-weight:500;color:var(--accent-ink);user-select:none}
details.theme-refs[open] summary{margin-bottom:6px}
details.theme-refs blockquote{font-size:12.5px}
.theme-ref-group{margin-top:10px;padding-top:8px;border-top:1px dashed var(--line)}
.theme-ref-group:first-of-type{margin-top:0;padding-top:0;border-top:0}
.theme-ref-head{font-size:12.5px;font-weight:600;color:var(--ink2);margin-bottom:2px;display:flex;align-items:center;gap:6px}
.theme-ref-summary{margin:4px 0 6px;font-size:12.5px;color:var(--ink2);line-height:1.6}
.pill{display:inline-flex;align-items:center;height:21px;padding:0 8px;border-radius:99px;font-size:11.5px;font-weight:500;border:1px solid var(--line2);color:var(--muted);background:var(--surface);white-space:nowrap}
.pill.pos{border-color:#b7ddca;background:#e6f4ec;color:#156b46}.pill.neg{border-color:#e9bfb2;background:#f8e7e1;color:#a3311d}.pill.neu{border-color:#ead9b0;background:#f8efd9;color:#855d12}
blockquote{background:#f7f5ef;margin:6px 0;padding:7px 12px;border-left:3px solid #cbd5c4;border-radius:4px;font-size:13px;color:#3b4654}
blockquote.neg-quote.comment{border-left:4px solid #1f8a5b;background:#eef5f0}
blockquote.neg-quote.danmaku{border-left:4px solid #e08a2e;background:#f8f1e7}
.src-dot{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:5px}
.src-dot.comment{background:#1f8a5b}
.src-dot.danmaku{background:#e08a2e}
.kw-chip.dm-chip{background:#f8f1e7;border-color:#e3cdb0;color:#8a5a1d}
table{border-collapse:collapse;width:100%;font-size:13px;background:#fff}
td,th{border:1px solid var(--line);padding:6px 10px;text-align:left}
th{background:var(--paper2);font-weight:600;font-size:12.5px}
.alert{background:#fdf2f2;border:1px solid #f3c1c1;color:#c0392b;border-radius:8px;padding:10px 14px}
.cov{background:#f7faff;border:1px solid #dbe6f5;border-radius:10px;padding:11px 15px;margin:14px 0;font-size:13px;color:#33415c;line-height:1.75}
.cov b{color:var(--ink)}.warn{color:#b45309}
.overall{background:var(--accent-soft);border:1px solid var(--accent-line);border-radius:12px;padding:13px 16px;font-size:14px}
.limits{font-size:13px;color:var(--ink2)}.limits li{margin:4px 0}
footer{color:var(--muted);font-size:12px;margin-top:26px;border-top:1px solid var(--line);padding-top:12px;display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px}
@media (max-width:720px){.chart-grid{grid-template-columns:1fr}.cards.perf-cards{grid-template-columns:repeat(4,minmax(0,1fr))}.cards.perf-rates{grid-template-columns:repeat(3,minmax(0,1fr))}.hbar-label.clip{width:140px}.hbar-words{display:none}.page{padding:18px 14px}}
@media print{body{background:#fff;margin:0;max-width:none}.page{border:0;box-shadow:none;padding:0}}
</style></head><body>
<div class="page">
<h1>《{{ work.title }}》反馈分析报告</h1>
<p class="meta">{{ work.platform }} · UP主 {{ work.author_name }} · 发布 {{ work.published_at[:10] or '未知' }} · 时长 {{ work.duration_s }}s · run_id {{ run_id }}</p>
{% if stats.alert %}<p class="alert">⚠️ {{ stats.alert }}</p>{% endif %}

<div class="cards">
<div class="card"><b>{{ stats.raw_count }}</b><span>采集评论</span></div>
<div class="card"><b>{{ stats.cleaned_count }}</b><span>去重后</span></div>
<div class="card"><b class="pos">{{ stats.pos_ratio }}%</b><span>正面</span></div>
<div class="card"><b class="neu">{{ stats.neutral_ratio }}%</b><span>中性</span></div>
<div class="card"><b class="neg">{{ stats.neg_ratio }}%</b><span>负面</span></div>
<div class="card"><b>{{ stats.data_coverage.platform_total or '—' }}</b><span>平台计数</span></div>
<div class="card"><b>{{ stats.data_coverage.enumerable }}</b><span>接口可枚举</span></div>
<div class="card"><b>{{ stats.data_coverage.unreachable }}</b><span>折叠/不可枚举</span></div>
<div class="card"><b>{{ stats.danmaku_count }}</b><span>弹幕</span></div>
</div>

<div class="cov">
<b>数据来源与口径</b><br>
采集方式：{{ '登录态' if stats.data_coverage.auth == 'login' else ('匿名（受限）' if stats.data_coverage.auth == 'anonymous' else '未知') }}
　采集时间：{{ (stats.data_coverage.snap_time or '未知')[:19].replace('T', ' ') }}<br>
评论：一级 {{ stats.data_coverage.top_level }} 条 + 楼中楼 {{ stats.data_coverage.replies }} 条 = <b>{{ stats.data_coverage.fetched_total }} 条</b>
　平台计数 {{ stats.data_coverage.platform_total }} 条　接口可枚举 {{ stats.data_coverage.enumerable }} 条　差额 {{ stats.data_coverage.unreachable }} 条
　{% if stats.data_coverage.platform_total %}覆盖率 <b>{{ stats.data_coverage.coverage_ratio }}%</b>（{{ stats.data_coverage.level_label }}）{% else %}平台未提供计数{% endif %}<br>
主题归纳样本：{{ stats.sample.desc }}<br>
</div>

<h2>数据总览</h2>
<div class="chart-grid">
  <div class="chart-card"><div class="chart-title">情绪分布</div>{{ chart_sentiment|safe }}</div>
  <div class="chart-card"><div class="chart-title">评论覆盖率：平台计数 vs 接口可枚举</div>{{ chart_coverage|safe }}</div>
  {% if chart_daily %}<div class="chart-card wide"><div class="chart-title">评论量按天分布</div>{{ chart_daily|safe }}</div>{% endif %}
  {% if chart_timeline %}<div class="chart-card wide"><div class="chart-title">弹幕时间轴密度（视频进度）</div>{{ chart_timeline|safe }}</div>{% endif %}
</div>

{% set vc = stats.video_context or {} %}
{% set overall = overall or stats.overall or '' %}
{% if vc.description or vc.tags or vc.chapters or vc.content_summary or overall %}
<h2>视频内容概览（内容侧）</h2>
<div class="chart-card" style="margin:12px 0">
{% if vc.description %}<div class="chart-title">视频简介</div><p style="white-space:pre-wrap;margin:0 0 10px;font-size:13.5px">{{ vc.description[:800] }}</p>{% endif %}
{% if overall %}<div class="chart-title" style="margin-top:12px">总体结论（LLM）</div><div class="overall" style="margin-top:6px">{{ overall }}</div>{% endif %}
{% if vc.tags %}<div class="chart-title">视频标签</div><div class="kw-cloud">{% for t in vc.tags %}<span class="kw-chip">{{ t }}</span>{% endfor %}</div>{% endif %}
{% if vc.author and (vc.author.follower is not none or vc.author.official_title) %}<p class="muted" style="font-size:12.5px;margin:8px 0 0">UP主 {{ work.author_name }}{% if vc.author.follower is not none %} · 粉丝 {{ '{:,}'.format(vc.author.follower) }}{% endif %}{% if vc.author.official_title %} · {{ vc.author.official_title }}{% endif %}</p>{% endif %}
{% if vc.content_summary %}<div class="chart-title" style="margin-top:12px">视频内容摘要 <span class="muted">· {{ vc.content_summary.source }}</span></div><p style="margin:0;font-size:13.5px">{{ vc.content_summary.text }}</p>{% if vc.content_summary.points %}<ol style="font-size:13px">{% for p in vc.content_summary.points %}<li>{{ p }}</li>{% endfor %}</ol>{% endif %}{% endif %}
{% if vc.chapters %}
<div class="chart-title" style="margin-top:12px">章节 × 弹幕热度（★ 为弹幕最密集章节）</div>
<table><tr><th>章节</th><th>时间段</th><th>弹幕</th><th>占弹幕</th><th>每分钟</th></tr>
{% for c in vc.chapters %}<tr><td>{{ c.content }}{% if c.is_peak %} ★{% endif %}</td><td>{{ c.from }}–{{ c.to }}</td><td>{{ c.danmaku_count }}</td><td>{{ c.danmaku_share }}%</td><td>{{ c.danmaku_per_min }}</td></tr>{% endfor %}
</table>
{% if vc.peak_moment %}<p class="muted" style="font-size:12px">弹幕峰值时刻 {{ vc.peak_moment.time }} 落在章节「{{ vc.peak_moment.content }}」。章节热度只反映弹幕注意力，不等于质量评价。</p>{% endif %}
{% endif %}
</div>
{% endif %}

{% set perf = stats.performance or {} %}
{% if perf.metrics %}
<h2>传播表现（数据侧）</h2>
<div class="cards perf-cards">
<div class="card"><b>{{ '{:,}'.format(perf.metrics.play) }}</b><span>播放</span></div>
<div class="card"><b>{{ '{:,}'.format(perf.metrics.like) }}</b><span>点赞</span></div>
<div class="card"><b>{{ '{:,}'.format(perf.metrics.coin) }}</b><span>投币</span></div>
<div class="card"><b>{{ '{:,}'.format(perf.metrics.favorite) }}</b><span>收藏</span></div>
<div class="card"><b>{{ '{:,}'.format(perf.metrics.share) }}</b><span>分享</span></div>
<div class="card"><b>{{ '{:,}'.format(perf.metrics.danmaku_count) }}</b><span>弹幕</span></div>
<div class="card"><b>{{ '{:,}'.format(perf.metrics.reply) }}</b><span>评论</span></div>
</div>
{% if perf.rates %}
<div class="cards perf-rates">
<div class="card"><b>{{ perf.rates.engagement }}%</b><span>互动率</span></div>
<div class="card"><b>{{ perf.rates.like }}%</b><span>点赞率</span></div>
<div class="card"><b>{{ perf.rates.coin }}%</b><span>投币率</span></div>
<div class="card"><b>{{ perf.rates.favorite }}%</b><span>收藏率</span></div>
<div class="card"><b>{{ perf.rates.share }}%</b><span>分享率</span></div>
</div>
{% endif %}
<p class="muted" style="font-size:12.5px">互动率 =（点赞+投币+收藏+分享）/ 播放。</p>
{% endif %}

<h2>主题分布</h2>
{% if chart_themes %}<div class="chart-card wide" style="margin-bottom:10px"><div class="chart-title">各主题声量（条数，颜色=主流情绪）</div>{{ chart_themes|safe }}</div>{% endif %}
{% if themes %}
<details class="theme-refs">
<summary>查看全部主题与评论引用（{{ total_ref_count }} 条引用）</summary>
{% for t in themes %}
<div class="theme-ref-group">
<div class="theme-ref-head">{{ '%02d'|format(loop.index) }} · {{ t.title }} · {{ t.count }} 条
<span class="pill {{ 'pos' if t.sentiment=='正面' else ('neg' if t.sentiment=='负面' else 'neu') }}">{{ t.sentiment }}</span></div>
{% if t.summary %}<p class="theme-ref-summary">{{ t.summary }}</p>{% endif %}
{% for c in t.comments %}<blockquote>「{{ c.content[:120] }}」—— {{ c.author_name }}（赞 {{ c.like_count }}，ID {{ c.comment_id }}）</blockquote>{% endfor %}
</div>
{% endfor %}
</details>
{% endif %}

{% if chart_keywords %}<h2>高频关键词</h2><div class="chart-card wide">{{ chart_keywords|safe }}</div>{% endif %}
{% if chart_sent_compare %}<h2>评论 vs 弹幕情感对比</h2><div class="chart-card wide">{{ chart_sent_compare|safe }}</div>{% endif %}
{% if chart_aspects %}<h2>讨论面分布</h2>
<div class="chart-card wide" style="margin-bottom:10px"><div class="chart-title">各反馈维度命中条数与情绪构成</div>{{ chart_aspects|safe }}</div>
<table><tr><th>维度</th><th>条数</th><th>占比</th><th>正/中/负</th><th>高频词</th></tr>
{% for row in stats.aspect_breakdown %}<tr><td>{{ row.name }}</td><td>{{ row.count }}</td><td>{{ row.share }}%</td><td>{{ row.pos }}/{{ row.neu }}/{{ row.neg }}</td><td>{{ '、'.join(row.top_words or []) }}</td></tr>{% endfor %}</table>{% endif %}

{% set di = stats.deep_insights or {} %}
{% if di %}
{% set dit = di.text or {} %}
{% set did = di.discussion or {} %}
<h2>深度洞察（文本与讨论）</h2>
<div class="chart-card" style="margin:12px 0">
{% if did %}
<div class="chart-title">讨论深度（楼中楼）</div>
<table><tr><th>回复数</th><th>评论条数</th></tr>
{% for k, v in did.dist.items() %}<tr><td>{{ k }} 条回复</td><td>{{ v }}</td></tr>{% endfor %}
</table>
<p class="muted" style="font-size:12.5px;margin:8px 0 0">平均每条评论 {{ did.avg_replies }} 条回复</p>
{% if did.top_discussed %}<p class="muted" style="font-size:12.5px;margin:8px 0 0">最能引发讨论的评论：</p>
{% for c in did.top_discussed %}<blockquote>「{{ c.content }}」—— {{ c.author_name }}（{{ c.reply_count }} 条回复，赞 {{ c.like_count }}）</blockquote>{% endfor %}{% endif %}
{% endif %}
{% if dit.question_ratio is not none %}<div class="chart-title" style="margin-top:12px">提问类评论 {{ dit.question_ratio }}%</div>
{% if dit.top_questions %}{% for q in dit.top_questions %}<blockquote>「{{ q.content }}」—— {{ q.author_name }}（赞 {{ q.like_count }}）</blockquote>{% endfor %}{% else %}<p class="muted" style="font-size:12.5px">未检测到提问类评论</p>{% endif %}{% endif %}
</div>
{% endif %}

{% if chart_danmaku %}<h2>弹幕热度分布</h2>
<div class="chart-card wide"><div class="chart-title">按视频进度（10 等分）的弹幕条数，深色为峰值区间</div>{{ chart_danmaku|safe }}</div>{% endif %}

<h2>高赞评论 TOP5</h2>
<table><tr><th>评论</th><th>作者</th><th>赞</th><th>情绪</th></tr>
{% for c in stats.top_comments[:5] %}{% set cfull = c.content %}{% if cfull|length > 110 %}
<tr><td><details class="cell-expand-box"><summary>「{{ cfull[:110] }}…」 <span class="muted">展开全文</span></summary>{{ cfull }}</details></td><td>{{ c.author_name }}</td><td>{{ c.like_count }}</td><td>{{ c.sentiment_label }}</td></tr>
{% else %}
<tr><td>{{ cfull }}</td><td>{{ c.author_name }}</td><td>{{ c.like_count }}</td><td>{{ c.sentiment_label }}</td></tr>
{% endif %}{% endfor %}</table>

{% set nega = (stats.deep_insights or {}).negative or {} %}
{% if nega.count %}
<h2>负面反馈分析 <span class="pill neg">评论 {{ nega.count }} 条 · 弹幕 {{ nega.danmaku.count }}</span></h2>
<div class="chart-card" style="margin:12px 0">
<div class="kv" style="margin:0 0 10px">
<div><span class="k"><i class="src-dot comment"></i>负面评论</span><span class="v num">{{ nega.count }} 条（占评论 {{ nega.share }}%）{% if nega.dedup_removed %}（已去重 {{ nega.dedup_removed }} 条相似重复）{% endif %}</span></div>
<div><span class="k"><i class="src-dot danmaku"></i>负面弹幕</span><span class="v num">{{ nega.danmaku.count }} 条</span></div>
<div><span class="k">负面评论累计获赞</span><span class="v num">{{ '{:,}'.format(nega.total_likes) }}</span></div>
{% if nega.total_replies %}<div><span class="k">负面评论累计回复</span><span class="v num">{{ '{:,}'.format(nega.total_replies) }}</span></div>{% endif %}
</div>
{% if nega.top_words %}<div class="chart-title">负面评论高频词</div><div class="kw-cloud">{% for w in nega.top_words %}<span class="kw-chip">{{ w }}</span>{% endfor %}</div>{% endif %}
{% if nega.hit_words %}<div class="chart-title" style="margin-top:12px">负面词命中（规则词表）</div><div class="kw-cloud">{% for x in nega.hit_words %}<span class="kw-chip">{{ x.word }} ×{{ x.count }}</span>{% endfor %}</div>{% endif %}
{% if nega.danmaku.hit_words %}<div class="chart-title" style="margin-top:12px">弹幕负面词命中</div><div class="kw-cloud">{% for x in nega.danmaku.hit_words %}<span class="kw-chip dm-chip">{{ x.word }} ×{{ x.count }}</span>{% endfor %}</div>{% endif %}
{% if nega.topics %}
<div class="chart-title" style="margin-top:12px">吐槽关注点分布（基于评论）</div>
<table><tr><th>关注点</th><th>条数</th><th>占比</th><th>最高赞</th></tr>
{% for tp in nega.topics %}<tr><td>{{ tp.name }}</td><td>{{ tp.count }}</td><td>{{ tp.share }}%</td><td>{{ tp.top_likes }}</td></tr>{% endfor %}</table>
{% endif %}
{% if nega.comments %}
<div class="chart-title" style="margin-top:12px"><i class="src-dot comment"></i>负面评论（按赞+回复排序，最多 20 条）</div>
{% for c in nega.comments[:20] %}<blockquote class="neg-quote comment">「{{ c.content[:160] }}{% if c.content|length > 160 %}…{% endif %}」—— {{ c.author_name }}（赞 {{ c.like_count }}{% if c.reply_count %}，{{ c.reply_count }} 条回复{% endif %}{% if c.hits %}，命中词：{{ c.hits[:4]|join('、') }}{% endif %}）</blockquote>{% endfor %}
{% endif %}
{% if nega.danmaku.list %}
<div class="chart-title" style="margin-top:12px"><i class="src-dot danmaku"></i>负面弹幕（按时间排序，最多 20 条）</div>
{% for d in nega.danmaku.list[:20] %}<blockquote class="neg-quote danmaku">「{{ d.content[:80] }}」（{{ (d.offset_ms // 60000)|int }}:{{ '%02d'|format((d.offset_ms // 1000) % 60) }} 处{% if d.hits %}，命中词：{{ d.hits[:3]|join('、') }}{% endif %}）</blockquote>{% endfor %}
{% endif %}
<p class="muted" style="font-size:12px">负面判定来自规则词表（与全报告情绪分布同一口径）；相似重复已合并；评论与弹幕分开排列——评论偏理性反馈，弹幕更情绪化。</p>
</div>
{% endif %}

<h2>局限与说明</h2>
<ul class="limits">
<li>主题与总体结论由模型基于上述样本归纳，可能与全站真实分布存在偏差；代表性以引用原话为准，每条引用均可在库内按评论 ID 回溯。</li>
<li>本次引用核验：{{ stats.citations_verified }}/{{ stats.citations_total }} 条通过，剔除无法回溯的引用 {{ stats.citations_dropped }} 条。</li>
<li>视频简介、标签、章节与 UP 主资料来自平台展示数据，指标为采样时点快照；视频侧信息只作背景，不构成质量评价或因果结论。未取得字幕时，内容侧仅覆盖简介、标签与章节。</li>
<li>「深度洞察（文本与讨论）」由规则计算：高频词覆盖评论与弹幕（各取前 600 条按点赞排序的评论 + 全部已采弹幕），讨论深度基于楼中楼回复数统计；不含互动率、观众构成等其余面板洞察。</li>
{% if work.platform == 'douyin' %}<li>抖音公开分享页链路仅提供作品元信息与互动计数（点赞/评论数/分享/收藏），评论内容与弹幕无公开数据源；本报告不含评论观点归纳，数据侧结论仅基于指标快照与视频上下文。</li>{% endif %}
{% if stats.data_coverage.level in ('partial','insufficient','unknown') %}<li>数据覆盖不足时，报告结论仅代表已采样本，不应直接当作全站结论；建议登录后重采并重新生成报告。</li>{% endif %}
<li>图表由本地内联 SVG 生成，离线可用、可直接打印为 PDF；数据口径见上方「数据来源与口径」。</li>
</ul>
<footer><span>run_id: {{ run_id }}</span><span>生成时间 {{ created_at }} · Vid Insights</span></footer>
</div>
</body></html>""")


def generate_report(work_pk: int, use_llm: bool = False, model: str | None = None, cancel_event=None) -> dict:
    """生成一份带引用核验的分析报告，落盘 MD + HTML 并入库。

    cancel_event（threading.Event，可选）用于合作式取消：置位后在下一个检查点抛 RuntimeError，
    不再继续调模型 / 写文件 / 写库（Agent 的工具调用超时时会置位它，避免超时后仍有副作用）。
    """
    settings = get_settings()
    run_id = new_run_id("report")
    start_run(run_id, "report")
    recorder = TraceRecorder(run_id, settings.data_dir, "report")

    def _stop_if_cancelled(where: str) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError(f"报告生成已取消（工具调用超时）：{where}，未写库")

    try:
        _stop_if_cancelled("开始前")
        node = recorder.begin("report.load_data", kind="db", attrs={"work_pk": work_pk, "tables": ["works", "comments", "danmaku"], "order": "评论按点赞降序"})
        data = _load_work_data(work_pk)
        recorder.end(
            node,
            detail=f"评论 {len(data['comments'])} / 弹幕 {len(data['danmaku'])}",
            attrs={"comments": len(data["comments"]), "danmaku": len(data["danmaku"]), "title": data["work"]["title"]},
        )
        work = data["work"]
        scope = {
            "work_pk": work_pk,
            "platform": work["platform"],
            "work_id": work["work_id"],
            "title": work["title"],
            "comments_in_db": len(data["comments"]),
            "danmaku_in_db": len(data["danmaku"]),
        }

        node = recorder.begin("clean.dedupe_sentiment", kind="pipeline", attrs={**scope, "step": "清洗去重 + 词表情感分类"})
        cleaned, clean_stats = clean_comments(data["comments"])
        recorder.end(node, detail=f"{clean_stats['raw_count']}→{clean_stats['cleaned_count']}", attrs=clean_stats)

        pos = sum(1 for c in cleaned if c["sentiment"] == 1)
        neg = sum(1 for c in cleaned if c["sentiment"] == -1)
        neu = len(cleaned) - pos - neg
        total = max(len(cleaned), 1)
        neg_ratio = round(neg / total * 100, 1)
        _stop_if_cancelled("LLM 主题归纳前")

        themes: list[dict] = []
        overall = ""
        usage: dict = {}
        if use_llm and llm.llm_available(settings) and cleaned:
            model_name = model or settings.llm_model
            node = recorder.begin(
                "llm.themes",
                kind="llm",
                detail=model_name,
                attrs={
                    **scope,
                    "model": model_name,
                    "base_url": settings.llm_base_url,
                    "temperature": 0.3,
                    "max_tokens": 2000,
                },
            )
            try:
                # 内部三步（构建提示词 / 调用 / 解析）作为子节点展开，父节点只做汇总；Token 记在「调用模型」子节点上
                themes, overall, usage = llm.themes_from_llm(settings, work, cleaned, model=model, trace=recorder, parent=node, cancel_event=cancel_event)
                batches = int((usage or {}).get("batches") or 0)
                assigned = int((usage or {}).get("assigned") or 0)
                failed_batches = int((usage or {}).get("failed_batches") or 0)
                recorder.end(
                    node,
                    detail=f"{batches or 1} 批 · 归类 {assigned}/{len(cleaned)} 条 · {len(themes)} 主题"
                           + (f" · {failed_batches} 批失败" if failed_batches else ""),
                    attrs={
                        "themes": [t["title"] for t in themes],
                        "citations": sum(len(t.get("comments") or []) for t in themes),
                        "overall_chars": len(overall),
                        "batches": batches or 1,
                        "assigned": assigned,
                        "failed_batches": failed_batches,
                    },
                )
            except Exception as exc:
                if cancel_event is not None and cancel_event.is_set():
                    raise
                recorder.end(node, status="failed", detail=str(exc)[:200], attrs={"error": type(exc).__name__, "fallback": "cluster.heuristic"})
                themes, overall = cluster.heuristic_themes(cleaned), ""
        else:
            why = "未勾选 LLM" if not use_llm else ("未配置 LLM key" if not llm.llm_available(settings) else "没有可归纳的评论")
            node = recorder.begin("cluster.heuristic", kind="pipeline", attrs={**scope, "reason": why, "buckets": [t for t, _ in cluster.ASPECT_BUCKETS]})
            themes = cluster.heuristic_themes(cleaned)
            recorder.end(node, detail=f"{len(themes)} 主题", attrs={"themes": [t["title"] for t in themes]})

        node = recorder.begin("report.verify_citations", kind="pipeline", attrs={**scope, "step": "主题内每条引用必须对应库内真实评论"})
        valid = {c["comment_id"]: c["content"] for c in cleaned}
        themes, dropped, verified = _verify_citations(themes, valid)
        citations_total = sum(len(t.get("comments") or []) for t in themes) + dropped
        recorder.end(
            node,
            detail=f"核验 {citations_total} 条，通过 {verified}，剔除 {dropped}",
            attrs={
                "valid_comment_ids": len(valid),
                "citations_checked": citations_total,
                "citations_verified": verified,
                "citations_dropped": dropped,
                "themes_kept": len(themes),
            },
        )

        alert = ""
        if cleaned and neg / total > ALERT_NEGATIVE_RATIO:
            alert = f"负面评论占比 {neg_ratio}%，超过 {int(ALERT_NEGATIVE_RATIO * 100)}% 预警线，建议优先查看负面主题"

        danmaku_dist = _danmaku_distribution(data["danmaku"], work["duration_s"])
        top_comments = [
            {
                "content": c["content"],
                "author_name": c["author_name"],
                "like_count": c["like_count"],
                "sentiment": c["sentiment"],
                "sentiment_label": SENTIMENT_LABEL[c["sentiment"]],
                "comment_id": c["comment_id"],
            }
            for c in cleaned[:8]
        ]
        # 数据口径与质量指标（报告呈现 / 历史报告对比的核心）
        coverage_info = _build_data_coverage(data["comments"], data["danmaku"], data["snapshot"], data["coverage"])
        if use_llm and llm.llm_available(settings) and cleaned and themes:
            batches = int(usage.get("batches") or 1) if usage else 1
            assigned = int(usage.get("assigned") or 0) if usage else 0
            failed = int(usage.get("failed_batches") or 0) if usage else 0
            if batches <= 1:
                desc = f"全部 {len(cleaned)} 条评论（分 1 批，一次送入模型）"
            else:
                desc = f"全部 {len(cleaned)} 条评论分 {batches} 批送入模型（每批 ≤ {llm.BATCH_MAX} 条），模型归类 {assigned} 条" + (f"；{failed} 批失败未计入" if failed else "")
            sample = {"mode": "llm", "sampled": len(cleaned), "total": len(cleaned), "batches": batches, "assigned": assigned, "failed_batches": failed, "desc": desc}
        elif use_llm and llm.llm_available(settings) and cleaned:
            # LLM 失败回退到规则版
            sample = {"mode": "rule", "sampled": len(cleaned), "total": len(cleaned),
                      "desc": f"全部 {len(cleaned)} 条评论按反馈维度分桶（规则兜底：LLM 调用失败）"}
        else:
            sample = {"mode": "rule", "sampled": len(cleaned), "total": len(cleaned),
                      "desc": f"全部 {len(cleaned)} 条评论按反馈维度分桶（规则版）"}
        analysis = _analysis_stats(cleaned, data["comments"], data["danmaku"], data["snapshot"], work["duration_s"])
        # 报告不只讲评论区：把采集到的视频侧语境（简介/标签/章节/摘要）与传播表现（指标快照）一起带入。
        node = recorder.begin("report.build_context", kind="pipeline", attrs={**scope, "snapshots": len(data.get("snapshots") or [])})
        video_context = _build_video_context(work, data["danmaku"], analysis.get("danmaku_peak_s"))
        performance = _build_performance(data.get("snapshots") or [])
        deep_insights = _build_deep_insights(data["comments"], data["danmaku"])
        recorder.end(
            node,
            detail=f"简介 {len(video_context.get('description') or '')} 字 · 标签 {len(video_context.get('tags') or [])} · "
                   f"章节 {len(video_context.get('chapters') or [])} · 快照 {performance.get('snapshots', 0)} · "
                   f"高频词 {len(deep_insights['text']['top_words'])} · 讨论深度 {deep_insights['discussion']['avg_replies']}",
            attrs={
                "has_description": bool(video_context.get("description")),
                "tags": len(video_context.get("tags") or []),
                "chapters": len(video_context.get("chapters") or []),
                "content_summary": bool(video_context.get("content_summary")),
                "snapshots": performance.get("snapshots", 0),
                "deep_insights": True,
            },
        )
        stats = {
            **clean_stats,
            "overall": overall,
            "pos_ratio": round(pos / total * 100, 1),
            "neutral_ratio": round(neu / total * 100, 1),
            "neg_ratio": neg_ratio,
            "danmaku_count": len(data["danmaku"]),
            "danmaku_distribution": danmaku_dist,
            "top_comments": top_comments,
            "alert": alert,
            "data_coverage": coverage_info,
            "sample": sample,
            "aspect_breakdown": analysis.get("aspect_breakdown") or [],
            "comment_volume_by_day": analysis.get("comment_volume_by_day") or [],
            "engagement_rate": analysis.get("engagement_rate"),
            "danmaku_timeline": analysis.get("danmaku_timeline") or [],
            "danmaku_peak_s": analysis.get("danmaku_peak_s"),
            "comment_sentiment": {"pos": pos, "neu": neu, "neg": neg},
            "danmaku_sentiment": _sentiment_counts([d["content"] for d in data["danmaku"]]),
            "citations_total": citations_total,
            "citations_verified": verified,
            "citations_dropped": dropped,
            "video_context": video_context,
            "performance": performance,
            "deep_insights": deep_insights,
        }

        _stop_if_cancelled("渲染前")
        node = recorder.begin("report.render", kind="pipeline", attrs={**scope, "outputs": ["markdown", "html"]})
        reports_dir = settings.data_dir / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        md_text = _render_markdown(work, stats, themes, overall, run_id)
        # —— 报告图表（纯内联 SVG / HTML 条形，离线可用）——
        day_rows = stats.get("comment_volume_by_day") or []
        chart_kwargs = {
            "chart_sentiment": charts.sentiment_donut(pos, neu, neg),
            "chart_coverage": charts.coverage_bar(coverage_info),
            "chart_themes": charts.theme_bars(themes),
            "chart_aspects": charts.aspect_stacked(stats.get("aspect_breakdown") or []),
            "chart_daily": charts.daily_bars(day_rows) if len(day_rows) >= 2 else "",
            "chart_danmaku": charts.danmaku_bars(danmaku_dist),
            "chart_timeline": charts.danmaku_timeline(stats.get("danmaku_timeline") or [], stats.get("danmaku_peak_s"), work.get("duration_s", 0)),
            "chart_keywords": "",
            "chart_sent_compare": "",
        }
        # 高频词从各维度聚合（按维度出现顺序取前 12）；表情/梗合并进来（×次数），供「高频关键词」一节展示
        top_words: list[str] = []
        for row in stats.get("aspect_breakdown") or []:
            for w in row.get("top_words") or []:
                if w not in top_words:
                    top_words.append(w)
        chart_kwargs["chart_keywords"] = charts.keyword_bars(top_words)
        deep = stats.get("deep_insights") or {}
        emote_chips = "".join(f'<span class="kw-chip">{charts._e(str(x["name"]))} ×{int(x["count"])}</span>' for x in (deep.get("text") or {}).get("top_emotes") or [])
        if emote_chips:
            chart_kwargs["chart_keywords"] += f'<div class="kw-cloud" style="margin-top:10px"><span class="chart-title" style="flex-basis:100%">表情 / 梗</span>{emote_chips}</div>'
        if stats.get("danmaku_sentiment") and stats.get("comment_sentiment"):
            chart_kwargs["chart_sent_compare"] = charts.sentiment_compare(stats["comment_sentiment"], stats["danmaku_sentiment"])
        html_text = _HTML_TEMPLATE.render(
            work=work, stats=stats, themes=themes, overall=overall, run_id=run_id,
            created_at=work.get("published_at", ""),
            total_ref_count=sum(len(t.get("comments") or []) for t in themes),
            **chart_kwargs
        )
        md_path = reports_dir / f"{run_id}.md"
        html_path = reports_dir / f"{run_id}.html"
        _stop_if_cancelled("写文件前")
        md_path.write_text(md_text, encoding="utf-8")
        html_path.write_text(html_text, encoding="utf-8")
        recorder.end(
            node,
            detail=html_path.name,
            attrs={
                "md_path": str(md_path),
                "html_path": str(html_path),
                "md_bytes": len(md_text.encode("utf-8")),
                "html_bytes": len(html_text.encode("utf-8")),
            },
        )

        _stop_if_cancelled("入库前")
        old_report_paths: list[str] = []
        with session_scope() as session:
            node = recorder.begin(
                "report.save",
                kind="db",
                attrs={**scope, "table": "analysis_reports", "run_id": run_id, "use_llm": bool(usage), "alert": alert or None},
            )
            # 每份作品只保留最新一份报告：新报告入库时替换旧记录并清理旧文件，不再存历史版本。
            old_reports = session.execute(select(AnalysisReport).where(AnalysisReport.work_fk == work_pk)).scalars().all()
            old_report_paths = [p for old in old_reports for p in (old.md_path, old.html_path) if p]
            for old in old_reports:
                session.delete(old)
            session.add(
                AnalysisReport(
                    work_fk=work_pk,
                    run_id=run_id,
                    use_llm=bool(usage),
                    themes=themes,
                    stats=stats,
                    md_path=str(md_path),
                    html_path=str(html_path),
                    comments_at_generation=len(data["comments"]),
                    coverage=coverage_info,
                    quality={
                        "citations_total": citations_total,
                        "citations_verified": verified,
                        "citations_dropped": dropped,
                        "sample": sample,
                        "grounded_ratio": round(verified / citations_total * 100, 1) if citations_total else None,
                    },
                )
            )
            recorder.end(
                node,
                detail=f"报告记录已入库（替换旧报告 {len(old_reports)} 份，只保留最新一份）",
                attrs={"themes": len(themes), "stats_keys": len(stats), "replaced_old": len(old_reports)},
            )
        for old_path in old_report_paths:
            try:
                Path(old_path).unlink(missing_ok=True)
            except OSError:
                pass

        recorder.finish("ok", note=f"{len(themes)} 主题, 负面 {neg_ratio}%")
        finish_run(run_id, "ok", tokens_in=recorder.tokens_in, tokens_out=recorder.tokens_out, note=f"《{work['title'][:24]}》· {len(themes)} 主题 · 负面 {neg_ratio}%")
        return {
            "run_id": run_id,
            "work": work,
            "themes": themes,
            "overall": overall,
            "stats": stats,
            "coverage": coverage_info,
            "md_path": str(md_path),
            "html_path": str(html_path),
            "markdown": md_text,
        }
    except Exception as exc:
        recorder.finish("failed", note=str(exc)[:300])
        finish_run(run_id, "failed", note=str(exc)[:300])
        raise
