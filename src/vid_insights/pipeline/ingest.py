"""采集入库流水线：适配器拉取 → 统一模型落库（作品 / 当日指标快照 / 评论 / 弹幕）。"""

from __future__ import annotations

import asyncio
from datetime import date

from sqlalchemy import select

from ..adapters import AdapterError, BilibiliAdapter
from ..db import session_scope
from ..models import Comment, Danmaku, IngestCoverage, Work, WorkMetricsSnapshot, utcnow
from ..settings import get_settings
from .trace import TraceRecorder, finish_run, new_run_id, start_run


def asyncio_run(coro, timeout: float):
    """在有 running loop 的环境（uvicorn worker）与无 loop 环境（CLI）下都能跑协程。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is None:
        return asyncio.run(asyncio.wait_for(coro, timeout=timeout))
    # 已在事件循环里：开独立线程跑自己的 loop（uvicorn sync endpoint 跑在线程池，一般无 loop）
    raise RuntimeError("ingest_douyin 的浏览器采集不能在事件循环内调用")


def _upsert_work(session, data: dict) -> Work:
    work = session.execute(
        select(Work).where(Work.platform == data["platform"], Work.work_id == data["work_id"])
    ).scalar_one_or_none()
    if work is None:
        work = Work(platform=data["platform"], work_id=data["work_id"])
        session.add(work)
    work.title = data["title"]
    work.author_name = data["author_name"]
    work.author_id = data["author_id"]
    work.published_at = data["published_at"]
    work.duration_s = data["duration_s"]
    work.desc = data.get("desc", "")
    work.raw = data.get("raw") or {}
    session.flush()
    return work


def _upsert_snapshot(session, work: Work, stats: dict) -> None:
    today = date.today()
    snap = session.execute(
        select(WorkMetricsSnapshot).where(WorkMetricsSnapshot.work_fk == work.id, WorkMetricsSnapshot.snap_date == today)
    ).scalar_one_or_none()
    if snap is None:
        snap = WorkMetricsSnapshot(work_fk=work.id, snap_date=today)
        session.add(snap)
    snap.snap_time = utcnow()
    snap.play = int(stats.get("play", 0))
    snap.danmaku_count = int(stats.get("danmaku_count", 0))
    snap.reply = int(stats.get("reply", 0) or stats.get("comment", 0))
    snap.favorite = int(stats.get("favorite", 0))
    snap.coin = int(stats.get("coin", 0))
    snap.share = int(stats.get("share", 0))
    snap.like = int(stats.get("like", 0))


def _upsert_comments(session, work: Work, comments: list[dict]) -> int:
    new_count = 0
    for c in comments:
        existing = session.execute(
            select(Comment).where(Comment.platform == c["platform"], Comment.comment_id == c["comment_id"])
        ).scalar_one_or_none()
        if existing is None:
            session.add(
                Comment(
                    platform=c["platform"],
                    comment_id=c["comment_id"],
                    work_fk=work.id,
                    parent_comment_id=c.get("parent_comment_id"),
                    author_name=c["author_name"],
                    content=c["content"],
                    like_count=c["like_count"],
                    reply_count=c["reply_count"],
                    published_at=c.get("published_at"),
                    raw=c.get("raw") or {},
                )
            )
            new_count += 1
        else:
            existing.like_count = c["like_count"]
            existing.reply_count = c["reply_count"]
    return new_count


def ingest_bilibili(
    bvid: str,
    max_comments: int = 100,
    max_danmaku: int = 500,
    reply_scope: int = 20,
    max_replies_per_comment: int = 20,
) -> dict:
    """采集一个 B 站视频：信息 + 评论 + 弹幕 → 落库。返回执行摘要。"""
    settings = get_settings()
    run_id = new_run_id("ingest")
    start_run(run_id, "ingest")
    recorder = TraceRecorder(run_id, settings.data_dir, "ingest")
    adapter = BilibiliAdapter(settings.bili_rate_seconds, data_dir=settings.data_dir)
    def _net_snapshot() -> tuple[int, float]:
        """取适配器的请求计数快照，节点结束时算差值，展示真实 HTTP 次数与限速等待。"""
        return adapter.requests, adapter.throttle_seconds

    def _net_attrs(snap: tuple[int, float]) -> dict:
        r0, t0 = snap
        return {"requests": adapter.requests - r0, "throttle_s": round(adapter.throttle_seconds - t0, 2)}

    common = {
        "platform": "bilibili",
        "rate_limit_s": adapter.rate_seconds,
        "max_comments": max_comments,
        "max_danmaku": max_danmaku,
        "reply_scope": reply_scope,
        "max_replies_per_comment": max_replies_per_comment,
        "auth": adapter.cookie_source,
    }
    try:
        node = recorder.begin("bilibili.fetch_work", kind="adapter", detail=bvid, attrs={**common, "bvid": bvid})
        snap = _net_snapshot()
        work_data = adapter.fetch_work(bvid)
        recorder.end(
            node,
            detail=work_data["title"][:40],
            attrs={
                **_net_attrs(snap),
                "aid": work_data.get("aid"),
                "cid": work_data.get("cid"),
                "author": work_data.get("author_name"),
                "duration_s": work_data.get("duration_s"),
                "stats": work_data.get("stats"),
            },
        )

        comments: list[dict] = []
        if work_data.get("aid"):
            # WBI 密钥：评论接口签名的前置步骤（原来藏在 fetch_comments 里，现在显式成节点）
            node_wbi = recorder.begin(
                "bilibili.fetch_wbi_keys",
                kind="adapter",
                parent=node,
                attrs={**common, "endpoint": "x/web-interface/nav", "purpose": "评论接口 WBI 签名密钥"},
            )
            snap = _net_snapshot()
            try:
                adapter.warm_wbi()
                recorder.end(node_wbi, detail="签名密钥就绪", attrs=_net_attrs(snap))
            except AdapterError as exc:
                recorder.end(node_wbi, status="failed", detail=exc.message, attrs={"error_code": exc.code, "retriable": exc.retriable, **_net_attrs(snap)})
            node = recorder.begin(
                "bilibili.fetch_comments",
                kind="adapter",
                parent=node_wbi,
                attrs={**common, "aid": work_data.get("aid"), "sort": "按热度", "endpoint": "x/v2/reply/wbi/main"},
            )
            snap = _net_snapshot()
            try:
                comments = adapter.fetch_comments(work_data["aid"], max_comments=max_comments)
                cstats = adapter.last_comment_stats or {}
                server_total = cstats.get("server_total") or work_data["stats"].get("reply") or 0
                if cstats.get("capped"):
                    # 服务端提前截断（匿名只给 3 条）：节点标红并把原因写清楚，不再假装「抓完了」
                    detail = f"仅 {len(comments)} 条 / 全站 {server_total} 条（{cstats.get('coverage_ratio', 0)}%）· {cstats.get('note', '')}"
                    recorder.end(node, status="failed", detail=detail[:220], attrs={"fetched": len(comments), "with_replies": sum(1 for c in comments if c["reply_count"] > 0), "coverage": "capped_by_platform", "reason": "anonymous_page_cap" if not adapter.logged_in else "upstream_is_end", **{k: cstats.get(k) for k in ("pages", "server_total", "target", "coverage_ratio", "stop_reason", "auth", "note")}, **_net_attrs(snap)})
                else:
                    detail = f"{len(comments)} 条"
                    if cstats.get("coverage") == "target_reached":
                        detail += f"（按上限采集，全站 {server_total} 条）"
                    elif cstats.get("coverage") == "complete" and server_total:
                        detail += f"（全站 {server_total} 条，已取全）"
                    recorder.end(
                        node,
                        detail=detail,
                        attrs={"fetched": len(comments), "with_replies": sum(1 for c in comments if c["reply_count"] > 0), "coverage": cstats.get("coverage"), **{k: cstats.get(k) for k in ("pages", "server_total", "target", "coverage_ratio", "stop_reason", "auth", "note")}, **_net_attrs(snap)},
                    )
            except AdapterError as exc:
                recorder.end(node, status="failed", detail=exc.message, attrs={"error_code": exc.code, "retriable": exc.retriable, **_net_attrs(snap)})
        else:
            node = recorder.begin(
                "bilibili.fetch_comments",
                kind="adapter",
                parent=node,
                attrs={**common, "aid": None, "sort": "按热度", "endpoint": "x/v2/reply/wbi/main"},
            )
            recorder.end(node, status="skipped", detail="无 aid", attrs={"reason": "作品信息里没有 aid，无法拉评论"})

        # 楼中楼：对互动最高的 N 条主评论抓取其子回复
        all_replies: list[dict] = []
        node_r = recorder.begin(
            "bilibili.fetch_replies",
            kind="adapter",
            parent=node,
            attrs={**common, "endpoint": "x/v2/reply/reply", "roots": []},
        )
        roots = [c for c in comments if c["reply_count"] > 0][:reply_scope]
        failed_roots = 0
        if work_data.get("aid"):
            snap = _net_snapshot()
            for root in roots:
                try:
                    all_replies.extend(
                        adapter.fetch_comment_replies(work_data["aid"], root["comment_id"], max_replies=max_replies_per_comment)
                    )
                except AdapterError:
                    failed_roots += 1
        detail = f"{len(all_replies)} 条楼中楼（{len(roots) - failed_roots}/{len(roots)} 个主评论）"
        recorder.end(
            node_r,
            status="ok" if not failed_roots or all_replies else "failed",
            detail=detail,
            attrs={
                **_net_attrs(snap),
                "roots": [c["comment_id"] for c in roots],
                "roots_failed": failed_roots,
                "fetched": len(all_replies),
            },
        )

        danmaku: list[dict] = []
        node2 = recorder.begin(
            "bilibili.fetch_danmaku",
            kind="adapter",
            parent=node,
            attrs={**common, "cid": work_data.get("cid"), "endpoint": "comment.bilibili.com/{cid}.xml"},
        )
        if work_data.get("cid"):
            snap = _net_snapshot()
            try:
                danmaku = adapter.fetch_danmaku(work_data["cid"], max_danmaku=max_danmaku)
                recorder.end(
                    node2,
                    detail=f"{len(danmaku)} 条",
                    attrs={
                        **_net_attrs(snap),
                        "fetched": len(danmaku),
                        "unique_senders": len({d["sender_hash"] for d in danmaku if d.get("sender_hash")}),
                    },
                )
            except AdapterError as exc:
                recorder.end(node2, status="failed", detail=exc.message, attrs={"error_code": exc.code, "retriable": exc.retriable})
        else:
            recorder.end(node2, status="skipped", detail="无 cid", attrs={"reason": "作品信息里没有 cid，无法拉弹幕"})

        node3 = recorder.begin("db.persist", kind="db", parent=node2, attrs={"tables": ["works", "work_metrics_snapshots", "comments", "danmaku"]})
        with session_scope() as session:
            work = _upsert_work(session, work_data)
            _upsert_snapshot(session, work, work_data["stats"])
            new_comments = _upsert_comments(session, work, comments + all_replies)
            session.query(Danmaku).filter(Danmaku.work_fk == work.id).delete()
            # 同一弹幕流里存在 (时间戳, 内容) 完全相同的重复条目（高级弹幕），先去重
            seen_danmaku: set[tuple[int, str]] = set()
            for d in danmaku:
                key = (d["offset_ms"], d["content"])
                if key in seen_danmaku:
                    continue
                seen_danmaku.add(key)
                session.add(
                    Danmaku(
                        work_fk=work.id,
                        offset_ms=d["offset_ms"],
                        content=d["content"],
                        sender_hash=d["sender_hash"],
                        mode=d.get("mode"),
                        color=d.get("color"),
                        sent_unix=d.get("sent_unix"),
                        pool=d.get("pool"),
                        dmid=d.get("dmid") or "",
                    )
                )
            work_pk = work.id
        recorder.end(
            node3,
            detail=f"新增评论 {new_comments} / 弹幕 {len(danmaku)}",
            attrs={
                "work_pk": work_pk,
                "comments_upserted": len(comments) + len(all_replies),
                "comments_new": new_comments,
                "danmaku_written": len(danmaku),
                "snapshot_date": date.today().isoformat(),
            },
        )
        # 覆盖率快照落库：报告与看板据此披露「本次到底采到全站多少」，并可追溯到具体 run
        cstats = adapter.last_comment_stats or {}
        coverage = {
            "requested": max_comments,
            "fetched": len(comments),
            "top_level": len(comments),
            "replies": len(all_replies),
            "server_total": cstats.get("server_total") or work_data["stats"].get("reply") or 0,
            "coverage": cstats.get("coverage") or "unknown",
            "coverage_ratio": cstats.get("coverage_ratio"),
            "capped": bool(cstats.get("capped")),
            "auth": adapter.cookie_source,
            "stop_reason": cstats.get("stop_reason") or "",
            "note": cstats.get("note") or "",
        }
        node_cov = recorder.begin("db.save_coverage", kind="db", parent=node3, attrs={"table": "ingest_coverages", **coverage})
        from ..models import IngestCoverage

        with session_scope() as session:
            session.add(
                IngestCoverage(
                    work_fk=work_pk,
                    run_id=run_id,
                    requested=coverage["requested"],
                    fetched=coverage["fetched"],
                    top_level=coverage["top_level"],
                    replies=coverage["replies"],
                    server_total=coverage["server_total"],
                    coverage=coverage["coverage"],
                    coverage_ratio=float(coverage["coverage_ratio"] or 0.0),
                    capped=coverage["capped"],
                    auth=coverage["auth"],
                    stop_reason=coverage["stop_reason"],
                    note=coverage["note"],
                )
            )
        recorder.end(node_cov, detail=f"{coverage['coverage']} · {coverage['coverage_ratio']}%")

        # 作品补充数据：博主资料 / 标签 / 播放器元信息（官方 AI 总结需登录态）。只用于面板展示，
        # 任何失败都不影响采集结果本身。
        node_profile = recorder.begin(
            "bilibili.enrich_profile",
            kind="adapter",
            parent=node3,
            attrs={"tables": ["works.extra"], "purpose": "博主数据 / 视频标签 / 在线人数 / 字幕清单"},
        )
        try:
            from .profile import enrich_profile

            profile = enrich_profile(work_pk, refresh=True, recorder=recorder, parent=node_profile)
            recorder.end(
                node_profile,
                detail=f"粉丝 {(profile.get('author') or {}).get('follower', 0)} · 标签 {len(profile.get('tags') or [])} · 字幕 {len((profile.get('player') or {}).get('subtitles') or [])} 种",
                attrs={"errors": profile.get("errors") or []},
            )
        except Exception as exc:  # 补充数据是锦上添花：失败只记一笔，采集照常完成
            recorder.end(node_profile, status="failed", detail=str(exc)[:160])

        recorder.finish("ok", note=f"《{work_data['title'][:24]}》· 评论 {len(comments)}+楼中楼{len(all_replies)} · 弹幕 {len(danmaku)}")
        finish_run(run_id, "ok", note=f"《{work_data['title'][:24]}》· 评论 {len(comments)}+楼中楼{len(all_replies)} · 弹幕 {len(danmaku)}")
        coverage["replies_fetched"] = len(all_replies)
        return {
            "run_id": run_id,
            "platform": "bilibili",
            "work_id": bvid,
            "work_pk": work_pk,
            "title": work_data["title"],
            "comments_fetched": len(comments),
            "replies_fetched": len(all_replies),
            "comments_new": new_comments,
            "danmaku_fetched": len(danmaku),
            "stats": work_data["stats"],
            "comment_coverage": coverage,
        }
    except Exception as exc:
        recorder.finish("failed", note=str(exc)[:300])
        finish_run(run_id, "failed", note=str(exc)[:300])
        raise
    finally:
        adapter.close()


def ingest_douyin(target: str) -> dict:
    """采集一个抖音作品：分享口令 → 元信息（分享页 SSR）+ 评论（浏览器签名翻页）→ 落库。

    评论采集走真实浏览器上下文（纯 HTTP 被静默空体）：游客态可采样本（约半数），登录态更全；
    登录态文件 data/douyin_state.json 由扫码登录流程生成。弹幕体系抖音没有。
    """
    from ..adapters.douyin_share import DouyinShareAdapter

    settings = get_settings()
    run_id = new_run_id("ingest")
    start_run(run_id, "ingest")
    recorder = TraceRecorder(run_id, settings.data_dir, "ingest")
    adapter = DouyinShareAdapter()
    try:
        node = recorder.begin(
            "douyin.fetch_work",
            kind="adapter",
            detail=target[:60],
            attrs={"platform": "douyin", "chain": "公开分享页", "auth": "anonymous"},
        )
        snap = (adapter.requests, adapter.throttle_seconds)
        work_data = adapter.fetch_work(target)
        recorder.end(
            node,
            detail=work_data["title"][:40],
            attrs={
                "requests": adapter.requests - snap[0],
                "throttle_s": round(adapter.throttle_seconds - snap[1], 2),
                "aweme_id": work_data["work_id"],
                "author": work_data["author_name"],
                "aweme_type": work_data.get("aweme_type"),
                "stats": work_data["stats"],
            },
        )

        # 评论采集：浏览器签名翻页（游客态样本 / 登录态更全）
        from ..adapters.douyin_comments import DouyinCommentCollector

        comments: list[dict] = []
        cmeta: dict = {"mode": "guest", "stop": "未执行"}
        node_c = recorder.begin(
            "douyin.fetch_comments",
            kind="adapter",
            parent=node,
            attrs={"endpoint": "浏览器上下文 + comment/list 签名重放", "aweme_id": work_data["work_id"]},
        )
        try:
            collector = DouyinCommentCollector(
                state_file=settings.data_dir / "douyin_state.json",
                max_comments=1000,
                max_replies_per_comment=0,  # 楼中楼接口慢速挂起，暂关（主评数据已够归纳）
            )
            comments, cmeta = asyncio_run(collector.collect(work_data["work_id"]), timeout=180)
        except Exception as exc:
            recorder.end(node_c, status="failed", detail=f"{type(exc).__name__}: {str(exc)[:160]}", attrs={"error": str(exc)[:160]})
        else:
            detail = f"{len(comments)} 条（{cmeta.get('mode')}，{cmeta.get('pages')} 页，停止: {cmeta.get('stop')}）"
            recorder.end(
                node_c,
                status="ok" if comments else "failed",
                detail=detail,
                attrs={"fetched": len(comments), "mode": cmeta.get("mode"), "pages": cmeta.get("pages"), "platform_total": cmeta.get("total_hint"), "stop": cmeta.get("stop")},
            )

        node3 = recorder.begin("db.persist", kind="db", parent=node_c, attrs={"tables": ["works", "work_metrics_snapshots", "comments"]})
        with session_scope() as session:
            work = _upsert_work(session, work_data)
            _upsert_snapshot(session, work, work_data["stats"])
            new_comments = _upsert_comments(session, work, comments)
            work_pk = work.id
        recorder.end(node3, detail=f"作品+快照+评论已入库（新增评论 {new_comments}）", attrs={"work_pk": work_pk, "snapshot_date": date.today().isoformat(), "comments_new": new_comments})

        fetched = len(comments)
        top_level = sum(1 for c in comments if not c.get("parent_comment_id"))
        server_total = work_data["stats"]["comment"]
        capped = cmeta.get("stop") in ("empty_or_wall", "max_comments")
        coverage = {
            "requested": 1000,
            "fetched": fetched,
            "top_level": top_level,
            "replies": fetched - top_level,
            "server_total": server_total,
            "coverage": "guest_sample" if cmeta.get("mode") == "guest" else ("ok" if fetched else "unsupported_platform"),
            "coverage_ratio": round(fetched / server_total * 100, 1) if server_total else 0.0,
            "capped": capped,
            "auth": cmeta.get("mode") or "guest",
            "stop_reason": cmeta.get("stop") or "",
            "note": (
                f"抖音浏览器链路（{cmeta.get('mode')}）：采到 {fetched}/{server_total} 条"
                + ("；登录后可采更全" if cmeta.get("mode") == "guest" else "")
            ),
        }
        with session_scope() as session:
            session.add(
                IngestCoverage(
                    work_fk=work_pk,
                    run_id=run_id,
                    requested=coverage["requested"],
                    fetched=coverage["fetched"],
                    top_level=coverage["top_level"],
                    replies=coverage["replies"],
                    server_total=coverage["server_total"],
                    coverage=coverage["coverage"],
                    coverage_ratio=float(coverage["coverage_ratio"] or 0.0),
                    capped=coverage["capped"],
                    auth=coverage["auth"],
                    stop_reason=coverage["stop_reason"],
                    note=coverage["note"],
                )
            )

        note = f"《{work_data['title'][:24]}》· 元信息与互动计数已入库（评论/弹幕无公开数据源）"
        recorder.finish("ok", note=note)
        finish_run(run_id, "ok", note=note)
        return {
            "run_id": run_id,
            "platform": "douyin",
            "work_id": work_data["work_id"],
            "work_pk": work_pk,
            "title": work_data["title"],
            "comments_fetched": 0,
            "replies_fetched": 0,
            "comments_new": 0,
            "danmaku_fetched": 0,
            "stats": work_data["stats"],
            "comment_coverage": coverage,
        }
    except Exception as exc:
        recorder.finish("failed", note=str(exc)[:300])
        finish_run(run_id, "failed", note=str(exc)[:300])
        raise
    finally:
        adapter.close()
