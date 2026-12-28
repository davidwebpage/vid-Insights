"""FastAPI 后端：采集、报告、数据查询与 Trace 查询。

前端（web/index.html）是纯静态页面，可单独部署到 Cloudflare Pages，
通过 API_BASE 指向本服务；本服务开启 CORS 配合跨域。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import asyncio
import json
import re
import threading
import time

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import select

from .. import __version__
from ..adapters.bilibili import extract_bvid
from ..db import init_db, session_scope
from ..models import AgentRun, AnalysisReport, Comment, Work, WorkMetricsSnapshot
from ..pipeline.ingest import ingest_bilibili, ingest_douyin
from ..pipeline.profile import build_subtitle_summary, enrich_profile, public_profile
from ..pipeline.report import content_summary_from_extra, generate_report
from ..pipeline.trace import parse_trace
from ..settings import get_settings

WEB_DIR = Path(__file__).resolve().parents[1] / "web"
_CN_TZ = ZoneInfo("Asia/Shanghai")  # 评论时间结构按北京时间统计（与 insights 口径一致）


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(title="Vid Insights", version=__version__, lifespan=lifespan)
settings = get_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)


class IngestRequest(BaseModel):
    bvid: str
    max_comments: int = Field(default=1000, ge=10, le=20000)
    max_danmaku: int = Field(default=500, ge=10, le=5000)
    reply_scope: int = 20
    max_replies_per_comment: int = 20


class ReportRequest(BaseModel):
    bvid: str | None = None
    work_pk: int | None = None
    use_llm: bool = False
    model: str | None = None


class ChatTurn(BaseModel):
    role: str
    content: str


# 扫码登录成功后的「自动重采」任务状态（一次只跑一个；前端轮询 /api/bili/login/reingest 看进度）
_REINGEST: dict = {"status": "idle"}
_REINGEST_LOCK = threading.Lock()


class LoginPollRequest(BaseModel):
    qrcode_key: str
    # 可选：扫码登录成功后，自动用新登录态重采这个作品（前端在「评论覆盖不足」提示里点「扫码登录并重采」时带上）
    reingest_bvid: str | None = None
    max_comments: int = Field(default=1000, ge=10, le=20000)
    max_danmaku: int = Field(default=500, ge=10, le=5000)
    # 重采后自动生成报告时，沿用主界面「LLM 归纳」开关和模型选择
    use_llm: bool = False
    model: str | None = None


class AgentAskRequest(BaseModel):
    question: str
    work_pk: int | None = None
    model: str | None = None
    # 同一会话的历史轮次（前端从会话消息里取最近几条），让追问能接上上文
    history: list[ChatTurn] = Field(default_factory=list)


def _local_dt(value: datetime | None) -> str | None:
    """SQLite 丢时区：读回的裸 datetime 按 UTC 补标记后转本地时间显示。"""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone().strftime("%Y-%m-%d %H:%M")


def _resolve_work(session, *, bvid: str | None, work_pk: int | None) -> Work:
    if work_pk:
        work = session.get(Work, work_pk)
    elif bvid:
        work = session.execute(
            select(Work).where(Work.platform == "bilibili", Work.work_id == extract_bvid(bvid))
        ).scalar_one_or_none()
    else:
        work = None
    if work is None:
        raise HTTPException(404, "作品不存在，请先采集（POST /api/ingest）")
    return work


@app.get("/api/health")
def health():
    return {"ok": True, "version": __version__}


@app.get("/api/ready")
def ready():
    """就绪探针：健康检查之外确认数据库可用（部署/容器编排用）。"""
    from sqlalchemy import text as _text

    try:
        with session_scope() as session:
            session.execute(_text("SELECT 1"))
        return {"ready": True, "version": __version__}
    except Exception as exc:  # pragma: no cover
        raise HTTPException(503, f"数据库不可用：{exc}") from exc


@app.post("/api/ingest")
def ingest(req: IngestRequest):
    """自动分流：抖音口令/链接走抖音分享页链路，BV 号走 B 站链路。"""
    text = (req.bvid or "").strip()
    from ..adapters.base import NOT_FOUND, AdapterError
    from ..adapters.bilibili import extract_bvid as _extract_bvid
    from ..adapters.douyin_share import extract_douyin_target

    is_douyin = bool(
        re.search(r"douyin\.com|v\.douyin\.com|iesdouyin\.com", text, re.I)
        or re.search(r"\b\d{18,19}\b", text)  # 18-19 位纯数字：抖音作品 ID（B 站 BV 是 BV+10 位字母数字）
        or re.search(r"[0-9A-Za-z]{2,8}[:：]/", text)  # 抖音口令码（如 6.17 IvS:/ ——App 复制的另一种形态）
    )
    if is_douyin and not _looks_like_bvid(text, _extract_bvid):
        try:
            return ingest_douyin(text)
        except AdapterError as exc:
            if exc.code == NOT_FOUND:
                # 口令里没有可解析的链接/ID（复制时截断）：给可操作的提示而不是 500
                raise HTTPException(
                    400,
                    "抖音口令里没有找到链接或作品 ID——请确认复制的是完整分享文本（应包含 https://v.douyin.com/xxx 或一串 18-19 位数字），"
                    "或直接在抖音 App 里点「复制链接」后重新粘贴。",
                )
            raise
    try:
        bvid = _extract_bvid(text)
    except AdapterError:
        # 两边都解析不了：大概率是复制时截断的口令。给可操作的提示而不是 500
        has_douyin_code = bool(re.search(r"[0-9A-Za-z]{2,8}[:：]/", text))
        hint = (
            "抖音口令里没有找到链接或作品 ID——请确认复制的是完整分享文本（应包含 https://v.douyin.com/xxx 或一串 18-19 位数字），"
            "或直接在抖音 App 里点「复制链接」后重新粘贴。"
            if has_douyin_code
            else "未识别到 B 站 BV 号或抖音链接/作品 ID——请粘贴完整链接（B 站 BV 号 / 抖音分享口令）"
        )
        raise HTTPException(400, hint)
    return ingest_bilibili(
        bvid,
        max_comments=req.max_comments,
        max_danmaku=req.max_danmaku,
        reply_scope=req.reply_scope,
        max_replies_per_comment=req.max_replies_per_comment,
    )


def _looks_like_bvid(text: str, extractor) -> bool:
    """输入里能成功提取 BV 号才算 B 站（避免抖音文案里出现长数字时误判）。"""
    try:
        extractor(text)
        return True
    except Exception:
        return False


@app.post("/api/report")
def report(req: ReportRequest):
    with session_scope() as session:
        work = _resolve_work(session, bvid=req.bvid, work_pk=req.work_pk)
        work_pk = work.id
    return generate_report(work_pk, use_llm=req.use_llm, model=req.model)


def _history_payload(req: AgentAskRequest) -> list[dict]:
    """透传同一会话的全部历史（user / assistant 轮次）。不再在这里截断条数：
    由 pipeline.agent.build_history_context 按字符预算整理——放得下就全部原文带入，放不下才把最早的来回折叠成摘要。"""
    return [{"role": t.role, "content": t.content} for t in req.history if t.role in ("user", "assistant") and t.content.strip()]


@app.post("/api/agent/ask")
def agent_ask(req: AgentAskRequest):
    """Agent 会话：LLM 多轮工具调用回答库内数据问题（同步返回，可能要几十秒）。"""
    from ..pipeline.agent import ask as run_agent

    try:
        return run_agent(req.question, work_pk=req.work_pk, model=req.model, history=_history_payload(req))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/agent/stream")
async def agent_stream(req: AgentAskRequest):
    """Agent 会话（SSE 流式）：实时推送「路由 Skill → 读取 Skill → 每轮思考 → 每次工具调用 → 回答」。

    事件均为 `data: {json}\n\n`，type 取值：
      start / node(begin|end) / thinking / thought / tool / answer / done / error / ping
    同步的 Agent 循环跑在工作线程里，通过队列把事件交给异步生成器；客户端断开时置位取消标志。
    """
    from ..pipeline.agent import _DONE, ask_stream

    if not (req.question or "").strip():
        raise HTTPException(400, "问题不能为空")
    q, cancel = ask_stream(req.question, work_pk=req.work_pk, model=req.model, history=_history_payload(req))

    async def gen():
        last_ping = asyncio.get_event_loop().time()
        try:
            while True:
                try:
                    event = q.get_nowait()
                except Exception:
                    event = None
                if event is _DONE:
                    break
                if event is None:
                    now = asyncio.get_event_loop().time()
                    if now - last_ping > 10:
                        last_ping = now
                        yield ": ping\n\n"
                    await asyncio.sleep(0.03)
                    continue
                yield "data: " + json.dumps(event, ensure_ascii=False, default=str) + "\n\n"
        finally:
            cancel()

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


@app.post("/api/agent/cancel/{run_id}")
def agent_cancel(run_id: str):
    """请求停止一次正在进行的流式会话：置位取消标志，SSE 流会在模型返回后以 cancelled 状态收尾。"""
    from ..pipeline.agent import cancel_run

    found = cancel_run(run_id)
    return {"ok": True, "found": found, "run_id": run_id}


# ======================================================================
# B 站扫码登录：前端输入链接即可采集；评论被匿名限流时在这里扫码，Cookie 只保存在本机
# ======================================================================


def _qr_svg(text: str) -> str:
    """把登录 URL 画成 SVG 二维码（segno 纯 Python，零外部服务）。"""
    import segno

    qr = segno.make(text, error="m")
    rows = ["".join("1" if cell else "0" for cell in row) for row in qr.matrix]
    n = len(rows)
    # 路径化：每个黑格画 1x1 方块，带 2 格静区；用 currentColor 跟随深浅主题
    rects = "".join(f"M{x + 2},{y + 2}h1v1h-1z" for y, row in enumerate(rows) for x, ch in enumerate(row) if ch == "1")
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n + 4} {n + 4}" shape-rendering="crispEdges" role="img" aria-label="B 站登录二维码">'
        f'<rect width="{n + 4}" height="{n + 4}" fill="#fff"/><path d="{rects}" fill="#111"/></svg>'
    )


def _login_state() -> dict:
    from ..adapters import bili_login

    settings = get_settings()
    saved = bili_login.load_saved_cookie(settings.data_dir)
    if not saved:
        return {"logged_in": False, "source": None, "env_cookie": bool(settings.bili_cookie or settings.bili_cookie_file)}
    info = bili_login.public_summary(saved)
    info["source"] = "qr_login"
    info["env_cookie"] = bool(settings.bili_cookie or settings.bili_cookie_file)
    return info


@app.get("/api/bili/login/status")
def bili_login_status():
    """当前是否已保存登录态（脱敏摘要，不含 Cookie 值）。"""
    return _login_state()


@app.post("/api/douyin/login/cookie")
def douyin_login_cookie(req: dict):
    """手动 Cookie 注入：用户在自己浏览器登录抖音 → F12 Console 执行 copy(document.cookie) →
    粘贴到弹窗。转换为 storage_state 格式保存，与扫码登录等价。"""
    from ..adapters.douyin_login import _LOGIN_COOKIE_NAMES

    raw = (req.get("cookie") or "").strip()
    if not raw:
        raise HTTPException(400, "Cookie 内容为空")
    cookies = []
    for kv in raw.split(";"):
        kv = kv.strip()
        if not kv or "=" not in kv:
            continue
        name, _, value = kv.partition("=")
        cookies.append({"name": name.strip(), "value": value.strip(), "domain": ".douyin.com", "path": "/"})
    if not cookies:
        raise HTTPException(400, "Cookie 格式无法解析（应为 name=value; name=value 形式）")
    names = {c["name"] for c in cookies}
    has_login = bool(_LOGIN_COOKIE_NAMES & names)
    state = {"cookies": cookies, "origins": []}
    f = settings.data_dir / "douyin_state.json"
    f.write_text(json.dumps(state, ensure_ascii=False))
    return {"saved": True, "cookie_count": len(cookies), "logged_in": has_login,
            "hint": None if has_login else "Cookie 里没有登录态字段（sessionid 等）——请确认是在已登录的抖音页复制的"}


@app.post("/api/douyin/login/begin")
def douyin_login_begin():
    """抖音扫码登录：启动无头浏览器展示二维码（截图），返回状态与二维码路径。"""
    from ..adapters.douyin_login import login_begin

    return login_begin(settings.data_dir)


@app.get("/api/douyin/login/poll")
def douyin_login_poll():
    """轮询抖音扫码登录状态。"""
    from ..adapters.douyin_login import login_poll

    return login_poll(settings.data_dir)


@app.delete("/api/douyin/login")
def douyin_login_logout():
    """退出抖音登录（清除本地登录态文件）。"""
    from ..adapters.douyin_login import login_logout

    return login_logout(settings.data_dir)


@app.get("/api/douyin/login/qr-image")
def douyin_login_qr_image():
    """当前会话的二维码截图（PNG）。"""
    from ..adapters.douyin_login import login_poll

    st = login_poll(settings.data_dir)
    qr = st.get("qr_path")
    if not qr or not Path(qr).exists():
        raise HTTPException(404, "二维码不存在（会话可能已结束）")
    return FileResponse(qr, media_type="image/png")


@app.post("/api/bili/login/qr")
def bili_login_qr():
    """生成 B 站扫码登录二维码（SVG）。用户用 B 站手机 App 扫码并在手机上确认。"""
    from ..adapters import bili_login

    try:
        qr = bili_login.generate_qr()
    except Exception as exc:
        raise HTTPException(502, f"获取登录二维码失败：{str(exc)[:160]}")
    return {"qrcode_key": qr["qrcode_key"], "expires_in": qr["expires_in"], "svg": _qr_svg(qr["url"])}


@app.post("/api/bili/login/poll")
def bili_login_poll(req: LoginPollRequest):
    """轮询扫码状态。登录成功后 Cookie 写入本机 data/bili_cookie.json（0600），不会返回给前端。

    若请求带了 reingest_bvid 且登录成功，会立刻用新的登录态重采该作品（同步返回摘要），
    前端拿到后可直接刷新看板看到拉满的评论。
    """
    from ..adapters import bili_login

    settings = get_settings()
    try:
        out = bili_login.poll_qr(req.qrcode_key, settings.data_dir)
    except Exception as exc:
        raise HTTPException(502, f"登录状态查询失败：{str(exc)[:160]}")
    if out.get("status") != "success":
        return out
    out["source"] = "qr_login"
    if req.reingest_bvid and settings.bili_auto_reingest:
        # 登录态采集一个 1000 条评论的视频需要约 1~2 分钟（限速 1.2s/请求）：放到后台线程跑，
        # poll 立刻返回，前端轮询 /api/bili/login/reingest 看进度——否则浏览器 fetch 会挂起几十秒，
        # 用户看到的就是「扫了没反应」。
        started = _start_reingest(
            req.reingest_bvid,
            req.max_comments,
            req.max_danmaku,
            use_llm=req.use_llm,
            model=req.model,
        )
        out["reingest"] = {"started": started, "status": "running"}
    return out


def _start_reingest(
    bvid: str,
    max_comments: int,
    max_danmaku: int,
    use_llm: bool = False,
    model: str | None = None,
) -> bool:
    """后台线程执行：用新登录态重采 → 重新生成报告。返回是否新启动了一个任务。"""
    with _REINGEST_LOCK:
        if _REINGEST.get("status") == "running":
            return False
        _REINGEST.clear()
        _REINGEST.update({"status": "running", "bvid": bvid, "started_at": time.time(), "phase": "ingest", "message": "正在用登录态采集评论…", "comments": None, "replies": None, "server_total": None, "coverage": None, "work_pk": None, "report": None, "error": None})

    def runner() -> None:
        try:
            from ..pipeline.ingest import ingest_bilibili
            from ..pipeline.report import generate_report

            ing = ingest_bilibili(bvid, max_comments=max_comments, max_danmaku=max_danmaku)
            cov = ing.get("comment_coverage") or {}
            _REINGEST.update({"phase": "report", "message": "评论已采完，正在重新生成报告…", "work_pk": ing["work_pk"], "comments": ing["comments_fetched"], "replies": ing["replies_fetched"], "server_total": cov.get("server_total"), "coverage": cov, "run_id": ing["run_id"], "elapsed_s": round(time.time() - _REINGEST["started_at"], 1)})
            rep = generate_report(ing["work_pk"], use_llm=use_llm, model=model)
            _REINGEST.update({"status": "done", "phase": "done", "message": "重采完成", "report_run_id": rep["run_id"], "themes": len(rep.get("themes") or []), "neg_ratio": (rep.get("stats") or {}).get("neg_ratio"), "elapsed_s": round(time.time() - _REINGEST["started_at"], 1)})
        except Exception as exc:  # 重采/报告失败不影响登录成功本身
            _REINGEST.update({"status": "error", "phase": "error", "message": f"重采失败：{str(exc)[:200]}", "error": str(exc)[:200], "elapsed_s": round(time.time() - _REINGEST.get("started_at", time.time()), 1)})

    threading.Thread(target=runner, name="vid_insights-reingest", daemon=True).start()
    return True


@app.get("/api/bili/login/reingest")
def bili_reingest_status():
    """查看扫码登录后自动重采的进度/结果。"""
    snap = {k: v for k, v in _REINGEST.items() if k != "started_at"}
    if _REINGEST.get("status") == "running":
        snap["elapsed_s"] = round(time.time() - _REINGEST["started_at"], 1)
    return snap


@app.delete("/api/bili/login")
def bili_login_logout():
    """退出登录：删除本机保存的 Cookie 文件。"""
    from ..adapters import bili_login

    settings = get_settings()
    removed = bili_login.clear_cookie(settings.data_dir)
    return {"ok": True, "removed": removed, "logged_in": False}


@app.get("/api/skills")
def list_skills():
    """已注册的 Skill 清单（文件名、触发词、工具白名单、正文预览）。"""
    from ..pipeline import skills

    return [{"name": s.name, "title": s.title, "description": s.description, "triggers": list(s.triggers), "tools": list(s.tools), "version": s.version, "chars": len(s.body), "body_preview": s.body[:240]} for s in skills.load_skills()]


@app.get("/api/memories")
def list_memories(limit: int = 100):
    """长期记忆列表（Agent 跨会话记住的用户偏好 / 身份 / 关注对象）。"""
    from ..pipeline import memory

    return memory.list_all(limit)


@app.delete("/api/memories/{memory_id}")
def delete_memory(memory_id: int):
    from ..pipeline import memory

    if not memory.forget(memory_id):
        raise HTTPException(404, "记忆不存在")
    return {"ok": True}


@app.post("/api/memories")
def create_memory(body: dict):
    """手动添加一条长期记忆（用户在「记忆」面板里自己写的偏好）。"""
    from ..pipeline import memory

    content = str(body.get("content") or "").strip()
    if not content:
        raise HTTPException(400, "content 不能为空")
    kind = str(body.get("kind") or "preference")
    added = memory.save([{"kind": kind if kind in ("preference", "identity", "focus") else "preference", "content": content[:300]}], source="manual")
    return {"added": added}


def _report_brief(rep, current_comments: int, is_latest: bool) -> dict:
    """报告摘要：带「生成时评论数 / 当前评论数 / 数据是否已过期」——历史报告与最新报告的关键区分。"""
    stats = rep.stats or {}
    gen = rep.comments_at_generation or stats.get("raw_count") or 0
    cov = rep.coverage or stats.get("data_coverage") or {}
    stale = bool(current_comments and gen and current_comments > gen * 1.1 + 5)
    return {
        "run_id": rep.run_id,
        "work_fk": rep.work_fk,
        "created_at": rep.created_at.isoformat() if rep.created_at else None,
        "use_llm": rep.use_llm,
        "theme_count": len(rep.themes or []),
        "neg_ratio": stats.get("neg_ratio"),
        "comments_at_generation": gen,
        "current_comments": current_comments,
        "is_stale": stale,
        "is_latest": is_latest,
        "coverage": {
            "server_total": cov.get("platform_total", cov.get("server_total")),
            "enumerable": cov.get("enumerable", cov.get("fetched_total")),
            "unreachable": cov.get("unreachable"),
            "coverage_ratio": cov.get("coverage_ratio"),
            "level_label": cov.get("level_label"),
            "auth": cov.get("auth"),
            "stop_reason": cov.get("stop_reason"),
        },
        "html_url": f"/api/reports/{rep.run_id}/html",
    }


@app.get("/api/works/{work_pk}")
def work_detail(work_pk: int):
    """作品详情：基本数据 + 最新指标 + 全部历史快照（时间序列）。"""
    with session_scope() as session:
        work = session.get(Work, work_pk)
        if work is None:
            raise HTTPException(404, "作品不存在")
        snaps = (
            session.execute(
                select(WorkMetricsSnapshot)
                .where(WorkMetricsSnapshot.work_fk == work_pk)
                .order_by(WorkMetricsSnapshot.snap_date)
            )
            .scalars()
            .all()
        )
        comment_count = len(session.execute(select(Comment.id).where(Comment.work_fk == work_pk)).all())
        from ..models import Danmaku

        danmaku_count = len(session.execute(select(Danmaku.id).where(Danmaku.work_fk == work_pk)).all())
        latest = snaps[-1] if snaps else None
        rep = session.execute(
            select(AnalysisReport).where(AnalysisReport.work_fk == work_pk).order_by(AnalysisReport.id.desc()).limit(1)
        ).scalar_one_or_none()
        from ..models import IngestCoverage

        cov = (
            session.execute(select(IngestCoverage).where(IngestCoverage.work_fk == work_pk).order_by(IngestCoverage.id.desc()).limit(1))
            .scalars()
            .first()
        )
        coverage = None
        if cov is not None:
            platform_total = cov.server_total or (latest.reply if latest else 0) or 0
            coverage = {
                "requested": cov.requested,
                "fetched": cov.fetched,
                "top_level": cov.top_level,
                "replies": cov.replies,
                "platform_total": platform_total,
                "enumerable": cov.top_level + cov.replies,
                "unreachable": max(0, platform_total - (cov.top_level + cov.replies)) if platform_total else 0,
                "coverage": cov.coverage,
                "coverage_ratio": cov.coverage_ratio,
                "capped": bool(cov.capped),
                "auth": cov.auth,
                "stop_reason": getattr(cov, "stop_reason", "") or "",
                "note": cov.note,
                "snap_time": _local_dt(cov.snap_time),
                "run_id": cov.run_id,
            }
        raw = work.raw or {}
        dimension = raw.get("dimension") or {}
        return {
            "work_pk": work.id,
            "platform": work.platform,
            "bvid": work.work_id,
            "title": work.title,
            "author_name": work.author_name,
            "author_id": work.author_id,
            "published_at": work.published_at.isoformat() if work.published_at else None,
            "duration_s": work.duration_s,
            "desc": work.desc,
            # 视频数据补充：封面 / 分区 / 版权类型 / 分辨率（都来自采集时保存的平台原始响应）
            "pic": raw.get("pic") or "",
            # 抖音媒体字段：分享页解析出的封面 / 播放链 / 图集图片（B 站作品为空，走 pic）
            "cover_url": raw.get("cover_url") or "",
            "video_play_url": raw.get("video_play_url") or "",
            "images": raw.get("images") or [],
            "aweme_type": raw.get("aweme_type"),
            "music_info": raw.get("music_info"),
            "tname": raw.get("tname_v2") or raw.get("tname") or "",
            "copyright": int(raw.get("copyright") or 0),
            "dimension": f"{dimension.get('width', 0)}×{dimension.get('height', 0)}" if dimension else "",
            "pages": len(raw.get("pages") or []) or 1,
            # 博主数据 / 视频标签 / 在线人数 / 字幕清单 / 官方 AI 总结 / 字幕摘要（按作品缓存，缺失为 None）
            "profile": public_profile(work.extra),
            "comment_count": comment_count,
            "danmaku_count": danmaku_count,
            "coverage": coverage,
            "latest_report": _report_brief(rep, comment_count, True) if rep else None,
            "latest": {
                "play": latest.play,
                "like": latest.like,
                "coin": latest.coin,
                "favorite": latest.favorite,
                "share": latest.share,
                "danmaku": latest.danmaku_count,
                "reply": latest.reply,
                "snap_date": latest.snap_date.isoformat(),
                "snap_time": _local_dt(latest.snap_time),
            }
            if latest
            else None,
            "snapshots": [
                {
                    "date": s.snap_date.isoformat(),
                    "time": _local_dt(s.snap_time) or s.snap_date.isoformat(),
                    "play": s.play,
                    "like": s.like,
                    "coin": s.coin,
                    "favorite": s.favorite,
                    "share": s.share,
                    "danmaku": s.danmaku_count,
                    "reply": s.reply,
                }
                for s in snaps
            ],
        }


@app.get("/api/proxy/video")
def proxy_video(url: str):
    """抖音播放链代理：浏览器 <video> 直接吃 aweme.snssdk.com 的 302 签名链会被 CORS 拦
    （302 中间域无 Access-Control-Allow-Origin），由后端流式转发。仅允许抖音域名白名单。"""
    import re as _re
    import httpx as _httpx

    if not _re.match(r"https://(aweme[.]snssdk[.]com|www[.]douyin[.]com)/aweme/v1/play(_wm)?/[?]", url or ""):
        raise HTTPException(403, "仅允许抖音播放链")
    try:
        # 抖音单视频 ~5-20MB：全量收到内存再回，避免流式转发与浏览器 Range 协商不一致
        # 引发 ERR_CONTENT_LENGTH_MISMATCH（上游限速时 chunked 断流）
        with _httpx.Client(timeout=60, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15"}) as client:
            resp = client.get(url)
        if resp.status_code != 200:
            raise HTTPException(502, f"上游返回 {resp.status_code}")
        return Response(
            content=resp.content,
            media_type=resp.headers.get("content-type", "video/mp4"),
            headers={"Accept-Ranges": "none", "Cache-Control": "private, max-age=3600"},
        )
    except _httpx.HTTPError as exc:
        raise HTTPException(502, f"视频流拉取失败：{exc}")


@app.get("/api/works/{work_pk}/profile")
def work_profile(work_pk: int, refresh: bool = False):
    """博主数据 / 视频标签 / 在线人数 / 字幕清单 / 官方 AI 总结。有 24 小时缓存；refresh=true 强制重拉。"""
    try:
        return enrich_profile(work_pk, refresh=refresh)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.post("/api/works/{work_pk}/summary")
def work_summary(work_pk: int, refresh: bool = False, model: str | None = None):
    """基于字幕生成「视频内容总结」（LLM）。同步接口：字幕下载 + 一次模型调用，通常 10-30 秒。"""
    try:
        return build_subtitle_summary(work_pk, model=model, refresh=refresh)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.get("/api/works/{work_pk}/comments")
def work_comments(work_pk: int, limit: int = 100, min_like: int = 0):
    with session_scope() as session:
        rows = (
            session.execute(
                select(Comment)
                .where(Comment.work_fk == work_pk, Comment.like_count >= min_like)
                .order_by(Comment.like_count.desc())
                .limit(limit)
            )
            .scalars()
            .all()
        )
        return [
            {
                "comment_id": c.comment_id,
                "parent_comment_id": c.parent_comment_id,
                "is_reply": c.parent_comment_id is not None,
                "author_name": c.author_name,
                "content": c.content,
                "like_count": c.like_count,
                "reply_count": c.reply_count,
                "published_at": c.published_at.isoformat()[:10] if c.published_at else None,
            }
            for c in rows
        ]


@app.get("/api/works/{work_pk}/danmaku")
def work_danmaku(work_pk: int, limit: int = 500):
    from ..models import Danmaku

    with session_scope() as session:
        rows = (
            session.execute(select(Danmaku).where(Danmaku.work_fk == work_pk).order_by(Danmaku.offset_ms).limit(limit))
            .scalars()
            .all()
        )
        return [
            {"offset_ms": d.offset_ms, "content": d.content, "time": f"{d.offset_ms // 60000}:{d.offset_ms % 60000 // 1000:02d}"}
            for d in rows
        ]


@app.get("/api/works/{work_pk}/insights")
def work_insights(work_pk: int):
    """深度洞察：互动质量/弹幕高能点/生命周期/观众构成(含跨作品画像)/文本洞察/讨论深度/健康度。"""
    from ..models import Danmaku
    from ..pipeline.insights import build_audience_baseline, build_audience_profile, compute_insights

    with session_scope() as session:
        work = session.get(Work, work_pk)
        if work is None:
            raise HTTPException(404, "作品不存在")
        work_ids = [w for w in session.execute(select(Work.id).order_by(Work.id.desc())).scalars().all()]
        # 全量取数：观众口径（独立观众/等级/性别/属地/粉丝牌）必须覆盖全部评论，
        # 与报告页口径一致；top600 截断会让 KPI 与指标卡对不上（实测 3002→578 的偏差即源于此）。
        comments = (
            session.execute(select(Comment).where(Comment.work_fk == work_pk).order_by(Comment.like_count.desc()))
            .scalars()
            .all()
        )
        danmaku_rows = session.execute(select(Danmaku).where(Danmaku.work_fk == work_pk)).scalars().all()
        snaps = (
            session.execute(
                select(WorkMetricsSnapshot).where(WorkMetricsSnapshot.work_fk == work_pk).order_by(WorkMetricsSnapshot.snap_date)
            )
            .scalars()
            .all()
        )
        # 跨作品观众画像基线：其余每个作品按同样口径各算一份 audience（light 模式，不传弹幕文本细节）
        def _light_audience(other_pk: int) -> dict | None:
            other = session.get(Work, other_pk)
            if other is None:
                return None
            cs = session.execute(select(Comment).where(Comment.work_fk == other_pk).order_by(Comment.like_count.desc())).scalars().all()
            ds = session.execute(select(Danmaku).where(Danmaku.work_fk == other_pk)).scalars().all()
            return compute_insights(
                work={"title": other.title, "duration_s": other.duration_s, "published_at": other.published_at.isoformat() if other.published_at else ""},
                comments=[{"content": c.content, "like_count": c.like_count, "reply_count": c.reply_count, "published_at": c.published_at.date() if c.published_at else None, "published_hour": None, "author_name": c.author_name, "raw": c.raw or {}} for c in cs],
                danmaku=[{"offset_ms": d.offset_ms, "content": d.content, "sender_hash": d.sender_hash} for d in ds],
                snapshots=[],
            ).get("audience")

        other_auds = [a for a in (_light_audience(other_id) for other_id in work_ids if other_id != work_pk) if a]
        baseline = build_audience_baseline(other_auds)
        return compute_insights(
            work={
                "title": work.title,
                "duration_s": work.duration_s,
                "published_at": work.published_at.isoformat() if work.published_at else "",
            },
            comments=[
                {
                    "content": c.content,
                    "like_count": c.like_count,
                    "reply_count": c.reply_count,
                    "published_at": c.published_at.date() if c.published_at else None,
                    # 评论时间结构按北京时间统计（SQLite 读回的是裸 UTC，必须先补 tz 再转，否则会被当成本地时间）
                    "published_hour": (c.published_at.replace(tzinfo=timezone.utc) if c.published_at.tzinfo is None else c.published_at).astimezone(_CN_TZ).hour if c.published_at else None,
                    "author_name": c.author_name,
                    "raw": c.raw or {},
                }
                for c in comments
            ],
            danmaku=[
                {
                    "offset_ms": d.offset_ms,
                    "content": d.content,
                    "sender_hash": d.sender_hash,
                    "mode": d.mode,
                    "color": d.color,
                    "sent_unix": d.sent_unix,
                    "pool": d.pool,
                }
                for d in danmaku_rows
            ],
            snapshots=[
                {
                    "date": s.snap_date.isoformat(),
                    "play": s.play,
                    "like": s.like,
                    "coin": s.coin,
                    "favorite": s.favorite,
                    "share": s.share,
                    "reply": s.reply,
                    "danmaku": s.danmaku_count,
                }
                for s in snaps
            ],
            baseline=baseline,
        )


@app.get("/api/works")
def list_works():
    """洞察记录列表：按最近快照时间降序（无快照的排最后，再按入库时间）。"""
    with session_scope() as session:
        works = session.execute(select(Work).order_by(Work.id.desc())).scalars().all()
        result = []
        for w in works:
            snap = session.execute(
                select(WorkMetricsSnapshot)
                .where(WorkMetricsSnapshot.work_fk == w.id)
                .order_by(WorkMetricsSnapshot.snap_date.desc())
                .limit(1)
            ).scalar_one_or_none()
            comment_count = len(session.execute(select(Comment.id).where(Comment.work_fk == w.id)).all())
            rep = session.execute(
                select(AnalysisReport).where(AnalysisReport.work_fk == w.id).order_by(AnalysisReport.id.desc()).limit(1)
            ).scalar_one_or_none()
            result.append(
                {
                    "work_pk": w.id,
                    "platform": w.platform,
                    "bvid": w.work_id,
                    "title": w.title,
                    "author_name": w.author_name,
                    "comment_count": comment_count,
                    "latest_play": snap.play if snap else None,
                    "latest_like": snap.like if snap else None,
                    "latest_snap_date": snap.snap_date.isoformat() if snap else None,
                    "latest_snap_time": _local_dt(snap.snap_time),
                    "latest_report": (
                        _report_brief(rep, comment_count, True)
                        if rep
                        else None
                    ),
                }
            )
        result.sort(key=lambda r: (r["latest_snap_date"] or "", r["latest_snap_time"] or ""), reverse=True)
        return result


@app.delete("/api/works/{work_pk}")
def delete_work(work_pk: int):
    """删除一个洞察记录（作品及其全部关联数据）：快照 / 评论 / 弹幕 / 报告 / 覆盖率 / Trace 文件 / 报告文件。"""
    from ..models import AgentMemory, AnalysisReport, Comment as CommentM, Danmaku as DanmakuM, IngestCoverage

    with session_scope() as session:
        work = session.get(Work, work_pk)
        if work is None:
            raise HTTPException(404, "作品不存在")
        title = work.title
        work_id = work.work_id
        # Trace / 报告文件：报告 run_id 直接来自本作品的报告记录；ingest run_id 来自覆盖率记录
        # （必须 .scalars()——漏了会拿到 ORM 元组，r.run_id 直接 AttributeError → 500）
        cov_run_ids = [r.run_id for r in session.execute(select(IngestCoverage).where(IngestCoverage.work_fk == work_pk)).scalars().all()]
        report_ids = [r.run_id for r in session.execute(select(AnalysisReport).where(AnalysisReport.work_fk == work_pk)).scalars().all() if r.run_id]
        # 级联清库（SQLite 无 FK 级联，逐表删）
        session.query(WorkMetricsSnapshot).filter(WorkMetricsSnapshot.work_fk == work_pk).delete()
        session.query(CommentM).filter(CommentM.work_fk == work_pk).delete()
        session.query(DanmakuM).filter(DanmakuM.work_fk == work_pk).delete()
        session.query(AnalysisReport).filter(AnalysisReport.work_fk == work_pk).delete()
        session.query(IngestCoverage).filter(IngestCoverage.work_fk == work_pk).delete()
        session.query(AgentMemory).filter(AgentMemory.work_pk == work_pk).delete(synchronize_session=False)
        session.delete(work)
        _deleted_files = []
        data_dir = get_settings().data_dir
        for rid in set(report_ids):
            for ext in ("md", "html"):
                f = data_dir / "reports" / f"{rid}.{ext}"
                if f.exists():
                    f.unlink()
                    _deleted_files.append(f.name)
    traces_dir = get_settings().data_dir / "traces"
    for rid in set(cov_run_ids):
        f = traces_dir / f"{rid}.jsonl"
        if f.exists():
            f.unlink()
            _deleted_files.append(f.name)
    return {"deleted": True, "work_pk": work_pk, "work_id": work_id, "title": title, "files_removed": _deleted_files}


@app.get("/api/runs")
def list_runs(limit: int = 20):
    with session_scope() as session:
        runs = session.execute(select(AgentRun).order_by(AgentRun.id.desc()).limit(limit)).scalars().all()
        return [
            {
                "run_id": r.run_id,
                "kind": r.kind,
                "status": r.status,
                "started_at": r.started_at.isoformat() if r.started_at else None,
                "finished_at": r.finished_at.isoformat() if r.finished_at else None,
                "tokens_in": r.tokens_in,
                "tokens_out": r.tokens_out,
                "note": r.note,
            }
            for r in runs
        ]


@app.get("/api/reports")
def list_reports(work_pk: int | None = None, limit: int = 20):
    with session_scope() as session:
        query = select(AnalysisReport).order_by(AnalysisReport.id.desc()).limit(limit)
        if work_pk:
            query = query.where(AnalysisReport.work_fk == work_pk)
        reports = session.execute(query).scalars().all()
        # 每个作品的当前评论数（用于判断历史报告是否已被新数据超越）
        counts: dict[int, int] = {}
        for r in reports:
            if r.work_fk not in counts:
                counts[r.work_fk] = len(
                    session.execute(select(Comment.id).where(Comment.work_fk == r.work_fk)).all()
                )
        latest_ids: dict[int, int] = {}
        for r in reports:
            latest_ids.setdefault(r.work_fk, r.id)
        return [_report_brief(r, counts.get(r.work_fk, 0), latest_ids.get(r.work_fk) == r.id) for r in reports]


@app.get("/api/reports/{run_id}")
def get_report_detail(run_id: str):
    """单份报告 JSON：主题、统计口径、覆盖率、质量指标（前端对比历史报告用）。"""
    with session_scope() as session:
        rep = session.execute(select(AnalysisReport).where(AnalysisReport.run_id == run_id)).scalar_one_or_none()
        if rep is None:
            raise HTTPException(404, f"报告不存在：{run_id}")
        current = len(session.execute(select(Comment.id).where(Comment.work_fk == rep.work_fk)).all())
        brief = _report_brief(rep, current, False)
        stats = dict(rep.stats or {})
        video_context = dict(stats.get("video_context") or {})
        # 字幕 LLM 摘要可能在报告生成之后才产生：读取旧报告时回填当前字幕摘要，
        # 避免「数据面板能看到总结，完整报告的视频简介下面却没有」。
        if not video_context.get("content_summary"):
            work = session.get(Work, rep.work_fk)
            live_summary = content_summary_from_extra(work.extra if work else None)
            if live_summary:
                video_context["content_summary"] = live_summary
                stats["video_context"] = video_context
        brief.update(
            {
                "themes": rep.themes or [],
                "stats": stats,
                "coverage": rep.coverage or (rep.stats or {}).get("data_coverage") or {},
                "quality": rep.quality or {},
            }
        )
        return brief


@app.get("/api/trace/{run_id}")
def get_trace(run_id: str):
    """执行树：节点（父子/耗时/Token/起止时间/attrs）+ 运行汇总。"""
    path = settings.data_dir / "traces" / f"{run_id}.jsonl"
    if not path.exists():
        raise HTTPException(404, f"Trace 不存在：{run_id}")
    return parse_trace(path)


@app.get("/api/reports/{run_id}/html")
def get_report_html(run_id: str):
    with session_scope() as session:
        rep = session.execute(select(AnalysisReport).where(AnalysisReport.run_id == run_id)).scalar_one_or_none()
    if rep is None:
        raise HTTPException(404, f"报告不存在：{run_id}")
    path = Path(rep.html_path)
    if not path.exists():
        # 数据目录整体搬迁后旧报告里的绝对路径会失效：按 run_id 在当前 data_dir/reports 兜底
        candidate = settings.data_dir / "reports" / f"{run_id}.html"
        if candidate.exists():
            path = candidate
    if not path.exists():
        raise HTTPException(404, f"报告文件不存在：{run_id}")
    return FileResponse(path, media_type="text/html")


app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
