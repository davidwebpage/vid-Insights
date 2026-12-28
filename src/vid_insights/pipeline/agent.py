"""M3 · Agent 会话：对库内数据提问，LLM 多轮工具调用 + 轮次/Token 预算治理 + Skill/记忆治理。

与报告流水线的区别：报告是固定步骤的脚本；Agent 的每一步由模型在环路里决定
（想 → 调工具 → 拿结果 → 再想），所以 Trace 是变长的执行图，结构对齐 EchoFrame 的分层：

    本次运行
      ├─ 意图识别（规则预处理：BV 号 / 上下文作品 / 关键词）
      ├─ 召回长期记忆（用户偏好 / 身份 / 关注对象，注入提示词）
      ├─ 路由 Skill（规则打分，记录候选与得分）
      ├─ 读取 Skill（命中的方法论原文 + 允许的工具白名单）
      ├─ 读取工具集（组装工具 schema 与预算）
      ├─ (模型思考·第 N 轮 → 工具·xxx → 上下文压缩?) × N
      ├─ 提取长期记忆（仅当用户明确说「记住…」等）
      └─ 结果交付 → 运行结束

协议：模型每轮只输出一个 JSON —— 要么 {"thought","action":{tool,arguments}}，要么 {"thought","answer"}。
全程只读数据库（generate_report 除外，它触发报告流水线并返回结果摘要）。
ask() 是同步版本；ask_stream() 额外产出实时事件（供 /api/agent/stream SSE 推送），两者共用同一实现。
"""

from __future__ import annotations

import inspect
import json
import re
import threading
import time
from pathlib import Path

from sqlalchemy import select

from ..adapters.bilibili import extract_bvid
from ..db import session_scope
from ..models import Comment, Danmaku, Work, WorkMetricsSnapshot
from ..settings import get_settings
from . import llm, memory, skills
from .insights import compute_insights
from .trace import TraceRecorder, finish_run, new_run_id, start_run

# ---------- 预算治理（防止模型循环失控） ----------
MAX_ROUNDS = 6            # 单次提问内最多"模型思考"次数
MAX_TOKENS_TOTAL = 48000  # 单次提问内的 Token 预算（入+出，按 usage 累计）：历史上下文每轮都会随 prompt 重发，预算要容得下「历史 + 最多 6 轮思考」；它只防失控循环，不限制历史长度（历史另有预算）
THINK_MAX_TOKENS = 2000   # 每轮思考的最大输出（sensenova 混合思考模型 reasoning 会占几百 token，500 会被截断成非法 JSON）
FEEDBACK_MAX_CHARS = 1200  # 工具结果回传给模型的长度上限（压 TPM）；超长按完整行截断，见 _tool_result_feedback

# ---------- 历史上下文（同一会话的先前轮次） ----------
# 不再按「条数」硬截断（旧版只带最近 8 条 = 4 个来回，第 5 个来回就忘了第 1 个来回）。
# 现在：全部历史都带；总字符超过 HISTORY_CHAR_BUDGET 时，把最早的一批来回折叠成一段摘要，
# 摘要不丢轮次（每个提问 + 回答要点都保留），越近的轮次越完整。
HISTORY_CHAR_BUDGET = 6000    # 历史消息的总字符预算（约 7k~8k token，中文按 1 字≈1.4 token 粗估）
HISTORY_TOKEN_BUDGET = 8500   # 对应的 token 预算（估算），写入 Trace 便于观察
HISTORY_MAX_TURNS = 60        # 最多回看的来回数（防御性上限：单会话 120 条消息，远超正常使用）
HISTORY_MSG_MAX_CHARS = 4000  # 单条消息上限：只截断异常超长的单条（如整篇报告粘贴），正常回答完整保留
HISTORY_FOLDED_ANSWER_CHARS = 150  # 折叠进摘要的旧回答保留多少字要点

BV_RE = re.compile(r"BV[0-9A-Za-z]{10}")
KEYWORD_HINTS = ["评论", "弹幕", "趋势", "播放", "点赞", "情绪", "高能", "洞察", "报告", "互动", "对比", "总结"]


# ======================================================================
# 工具集（Trace 里的「读取工具集」节点展示的就是这份清单）
# ======================================================================

def _work_exists(work_pk: int) -> Work:
    with session_scope() as session:
        work = session.get(Work, work_pk)
        if work is None:
            raise ValueError(f"作品 pk={work_pk} 不存在，请先用 list_works 查看已采集作品")
        return work


def tool_list_works(limit: int = 10) -> list[dict]:
    limit = max(1, min(int(limit), 50))
    with session_scope() as session:
        works = session.execute(select(Work).order_by(Work.id.desc()).limit(limit)).scalars().all()
        out = []
        for w in works:
            snap = session.execute(
                select(WorkMetricsSnapshot).where(WorkMetricsSnapshot.work_fk == w.id).order_by(WorkMetricsSnapshot.snap_date.desc()).limit(1)
            ).scalar_one_or_none()
            comments = len(session.execute(select(Comment.id).where(Comment.work_fk == w.id)).all())
            out.append(
                {
                    "work_pk": w.id,
                    "bvid": w.work_id,
                    "title": w.title[:60],
                    "author": w.author_name,
                    "comment_count": comments,
                    "play": snap.play if snap else None,
                    "like": snap.like if snap else None,
                }
            )
        return out


def tool_get_work_stats(work_pk: int) -> dict:
    _work_exists(work_pk)
    with session_scope() as session:
        work = session.get(Work, work_pk)
        snap = session.execute(
            select(WorkMetricsSnapshot).where(WorkMetricsSnapshot.work_fk == work_pk).order_by(WorkMetricsSnapshot.snap_date.desc()).limit(1)
        ).scalar_one_or_none()
        comments = len(session.execute(select(Comment.id).where(Comment.work_fk == work_pk)).all())
        danmaku = len(session.execute(select(Danmaku.id).where(Danmaku.work_fk == work_pk)).all())
        stat = dict(snap.__dict__) if snap else {}
        stat.pop("_sa_instance_state", None)
        return {
            "work_pk": work_pk,
            "title": work.title,
            "author": work.author_name,
            "duration_s": work.duration_s,
            "published_at": work.published_at.isoformat()[:10] if work.published_at else None,
            "comment_count": comments,
            "danmaku_count": danmaku,
            "latest_snapshot": stat or None,
        }


def tool_search_comments(work_pk: int, keyword: str | None = None, min_like: int = 0, limit: int = 20) -> list[dict]:
    _work_exists(work_pk)
    limit = max(1, min(int(limit), 50))
    with session_scope() as session:
        rows = session.execute(
            select(Comment).where(Comment.work_fk == work_pk, Comment.like_count >= int(min_like)).order_by(Comment.like_count.desc())
        ).scalars().all()
        if keyword:
            rows = [c for c in rows if keyword.lower() in (c.content or "").lower()]
        return [
            {
                "comment_id": c.comment_id,
                "author": c.author_name,
                "content": c.content[:120],
                "like": c.like_count,
                "is_reply": bool(c.parent_comment_id),
            }
            for c in rows[:limit]
        ]


def tool_get_danmaku(work_pk: int, start_s: int = 0, end_s: int | None = None, limit: int = 40) -> list[dict]:
    _work_exists(work_pk)
    limit = max(1, min(int(limit), 100))
    with session_scope() as session:
        query = select(Danmaku).where(Danmaku.work_fk == work_pk, Danmaku.offset_ms >= int(start_s) * 1000).order_by(Danmaku.offset_ms)
        if end_s is not None:
            query = query.where(Danmaku.offset_ms < int(end_s) * 1000)
        rows = session.execute(query.limit(limit)).scalars().all()
        return [{"time": f"{d.offset_ms // 60000}:{d.offset_ms % 60000 // 1000:02d}", "content": d.content[:80]} for d in rows]


def tool_get_trend(work_pk: int) -> list[dict]:
    _work_exists(work_pk)
    with session_scope() as session:
        snaps = session.execute(
            select(WorkMetricsSnapshot).where(WorkMetricsSnapshot.work_fk == work_pk).order_by(WorkMetricsSnapshot.snap_date)
        ).scalars().all()
        return [
            {"date": s.snap_date.isoformat(), "play": s.play, "like": s.like, "coin": s.coin, "favorite": s.favorite, "share": s.share}
            for s in snaps
        ]


def tool_get_insights(work_pk: int) -> dict:
    _work_exists(work_pk)
    with session_scope() as session:
        work = session.get(Work, work_pk)
        comments = session.execute(select(Comment).where(Comment.work_fk == work_pk).order_by(Comment.like_count.desc()).limit(600)).scalars().all()
        danmaku = session.execute(select(Danmaku).where(Danmaku.work_fk == work_pk)).scalars().all()
        snaps = session.execute(
            select(WorkMetricsSnapshot).where(WorkMetricsSnapshot.work_fk == work_pk).order_by(WorkMetricsSnapshot.snap_date)
        ).scalars().all()
    out = compute_insights(
        work={"title": work.title, "duration_s": work.duration_s, "published_at": work.published_at.isoformat() if work.published_at else ""},
        comments=[
            {"content": c.content, "like_count": c.like_count, "reply_count": c.reply_count, "published_at": c.published_at.date() if c.published_at else None, "author_name": c.author_name, "raw": c.raw or {}}
            for c in comments
        ],
        danmaku=[{"offset_ms": d.offset_ms, "content": d.content, "sender_hash": d.sender_hash} for d in danmaku],
        snapshots=[
            {"date": s.snap_date.isoformat(), "play": s.play, "like": s.like, "coin": s.coin, "favorite": s.favorite, "share": s.share, "reply": s.reply, "danmaku": s.danmaku_count}
            for s in snaps
        ],
    )
    # 压缩：只保留模型用得上的摘要
    return {
        "engagement": out["engagement"],
        "danmaku_energy": {"peaks": out["danmaku_energy"]["peaks"][:3], "first30_share": out["danmaku_energy"]["first30_share"]},
        "text_top_words": out["text"]["top_words"][:10],
        "health_flags": out["health"]["flags"],
        "content_type_guess": out["engagement"]["content_type_guess"],
    }


def tool_generate_report(work_pk: int, use_llm: bool = False, model: str | None = None, cancel_event=None) -> dict:
    """触发报告流水线（默认规则版，零费用；use_llm=true 会真实调用模型，较慢）。"""
    from .report import generate_report

    _work_exists(work_pk)
    result = generate_report(work_pk, use_llm=bool(use_llm), model=model, cancel_event=cancel_event)
    return {
        "run_id": result["run_id"],
        "theme_count": len(result["themes"]),
        "themes": [t["title"] for t in result["themes"]],
        "neg_ratio": result["stats"].get("neg_ratio"),
        "md_path": result["md_path"],
    }


TOOLS: list[dict] = [
    {
        "name": "list_works",
        "label": "已采集作品列表",
        "desc": "列出已入库的视频（work_pk / 标题 / UP主 / 评论数 / 播放点赞）。回答任何问题前，如果不确定操作哪个作品，先调用它。",
        "args": {"limit": "int，可选，默认 10"},
        "fn": tool_list_works,
    },
    {
        "name": "get_work_stats",
        "label": "作品统计",
        "desc": "单个作品的最新指标快照（播放/点赞/投币/收藏/分享）与已采评论弹幕数。",
        "args": {"work_pk": "int，必填"},
        "fn": tool_get_work_stats,
    },
    {
        "name": "search_comments",
        "label": "搜索评论",
        "desc": "按关键词/最低点赞过滤某作品的评论，按点赞降序返回。",
        "args": {"work_pk": "int，必填", "keyword": "str，可选", "min_like": "int，可选", "limit": "int，可选，默认 20"},
        "fn": tool_search_comments,
    },
    {
        "name": "get_danmaku",
        "label": "弹幕样本",
        "desc": "按时间段取某作品的弹幕（时间正序）。",
        "args": {"work_pk": "int，必填", "start_s": "int，起始秒，默认 0", "end_s": "int，结束秒，可选", "limit": "int，可选，默认 40"},
        "fn": tool_get_danmaku,
    },
    {
        "name": "get_trend",
        "label": "指标趋势",
        "desc": "作品按天的指标快照时间序列（播放/点赞/投币/收藏/分享）。",
        "args": {"work_pk": "int，必填"},
        "fn": tool_get_trend,
    },
    {
        "name": "get_insights",
        "label": "深度洞察摘要",
        "desc": "互动质量/弹幕高能点/高频词/健康度预警的规则计算摘要。",
        "args": {"work_pk": "int，必填"},
        "fn": tool_get_insights,
    },
    {
        "name": "generate_report",
        "label": "生成分析报告",
        "desc": "触发一次报告流水线并返回主题摘要。use_llm=false 规则版零费用秒回；use_llm=true 真实调模型，可能要几十秒。",
        "args": {"work_pk": "int，必填", "use_llm": "bool，可选，默认 false"},
        "side_effect": True,  # 会写库；超时后不再在本轮重复执行，避免后台线程与重试各写一份
        "fn": tool_generate_report,
    },
]

TOOL_MAP = {t["name"]: t for t in TOOLS}


def _tools_prompt(tools: list[dict] | None = None) -> str:
    return "\n".join(f"- {t['name']}({t['args']})：{t['desc']}" for t in (tools or TOOLS))


def build_system_prompt(loaded_skills: list[skills.Skill] | None = None, allowed_tools: list[dict] | None = None) -> str:
    """按本轮命中的 Skill 组装系统提示词：工具清单 → 方法论（Skill 原文）→ 规则。"""
    loaded_skills = loaded_skills or []
    tools = allowed_tools if allowed_tools is not None else TOOLS
    prompt = f"""你是 Vid Insights 的数据问答 Agent，基于本地数据库回答关于已采集视频的问题。

可用工具（一轮只能调用一个）：
{_tools_prompt(tools)}

规则：
1. 每轮只输出一个 JSON 对象，禁止输出其他文字；
2. 需要数据时输出：{{"thought": "一句话", "action": {{"tool": "工具名", "arguments": {{…}}}}}}；
3. 信息足够时立即输出：{{"thought": "一句话", "answer": "最终中文回答（结论+关键数字+数据来源）"}}；
4. 打招呼、闲聊或与数据无关的问题，直接用 answer 回应，不调用工具；
5. 不确定操作哪个作品时，先调用一次 list_works；拿到数据后**立即作答，同一工具不要连续调用超过 2 次**；
6. 数据缺失时如实说明，不要编造数字；
7. 最终 answer 使用 Markdown：先给结论，再用列表/表格列关键数字，必要时引用评论原话。"""
    if loaded_skills:
        prompt += "\n\n## 本次已载入的 Skill（方法论，必须遵循）\n"
        for sk in loaded_skills:
            prompt += f"\n### Skill · {sk.title}（{sk.name}）\n{sk.body}\n"
        names = [sk.name for sk in loaded_skills]
        prompt += f"\n注意：本轮只允许调用上面「可用工具」列出的工具（由 Skill {', '.join(names)} 声明的白名单与基础定位工具合并而来）。\n"
    return prompt


def _merge_tool_whitelist(loaded_skills: list[skills.Skill]) -> list[dict]:
    """Skill 声明的工具白名单取并集；只要载入了 Skill，就始终保留 list_works 用于定位作品。"""
    if not loaded_skills:
        return list(TOOLS)
    allowed: list[str] = []
    for sk in loaded_skills:
        for name in sk.tools:
            if name in TOOL_MAP and name not in allowed:
                allowed.append(name)
    if "list_works" not in allowed:
        allowed.insert(0, "list_works")
    # 保持 TOOLS 原始顺序，提示词稳定
    return [t for t in TOOLS if t["name"] in allowed]


# ======================================================================
# 主流程
# ======================================================================

KEEP_RECENT = 4  # 上下文压缩时保留的最近消息数（= 最近 2 轮工具往返）


def _extract_json(text: str) -> dict:
    """从模型输出里稳健地取出 JSON 对象：兼容 ```json 代码块、前后夹杂说明文字、字符串里含花括号。"""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("模型输出为空")
    candidates: list[str] = []
    fenced = re.search(r"```(?:json)?\s*(.*?)```", raw, re.DOTALL)
    if fenced:
        candidates.append(fenced.group(1).strip())
    candidates.append(raw)
    start = raw.find("{")
    if start >= 0:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(raw)):
            ch = raw[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        candidates.append(raw[start : i + 1])
                        break
    for cand in candidates:
        try:
            data = json.loads(cand)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    raise ValueError(f"模型输出不是 JSON 对象：{raw[:120]}")


def _answer_text(value) -> str:
    """answer 理论上应是字符串；模型偶尔给对象/数组，转成可读文本而不是 Python repr。"""
    if isinstance(value, str):
        return value.strip()
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False, indent=2)


def _tool_result_feedback(name: str, result) -> str:
    """把工具结果变成回传模型的一段合法 JSON；超长时按「完整行」截断并说明缺了多少。

    旧版直接对序列化字符串硬切 FEEDBACK_MAX_CHARS 个字符：list 结果会被切成半行，
    模型看到的是一段不完整的 JSON、也不知道共多少条，容易反复换 limit 重查
    （真实模型 golden set 里出现过：list_works 被截断后连调 4 次 list_works）。
    """
    payload = {"tool": name, "result": result if isinstance(result, (dict, list)) else str(result)}
    body = json.dumps(payload, ensure_ascii=False, default=str)
    if len(body) <= FEEDBACK_MAX_CHARS:
        return body

    if isinstance(result, list) and result:
        # 行式结果：只保留完整行，直到预算；告诉模型「显示了多少 / 总共多少」
        total = len(result)
        kept: list = []
        note = "结果过长已截断：只显示前 {shown}/{total} 条完整记录（不是全集）；如需后续数据请用更小的 limit 或过滤条件分次查询，不要当成全集"
        for item in result:
            probe = {
                "tool": name, "result": kept + [item], "truncated": True,
                "shown_rows": len(kept) + 1, "total_rows": total,
                "note": note.format(shown=len(kept) + 1, total=total),
            }
            if len(json.dumps(probe, ensure_ascii=False, default=str)) > FEEDBACK_MAX_CHARS:
                break
            kept.append(item)
        if kept:
            return json.dumps(
                {
                    "tool": name, "result": kept, "truncated": True,
                    "shown_rows": len(kept), "total_rows": total,
                    "note": note.format(shown=len(kept), total=total),
                },
                ensure_ascii=False, default=str,
            )

    # 非行式结果 / 连一行都放不下：退化为字符串截断（仍是合法 JSON）
    payload["result"] = json.dumps(payload["result"], ensure_ascii=False, default=str)[:FEEDBACK_MAX_CHARS] + "…（结果过长已截断）"
    payload["truncated"] = True
    payload["note"] = "结果超长已截断；这是不完整的数据，如需更多请用更小的 limit 或加过滤条件重新查询，不要把它当成全集"
    return json.dumps(payload, ensure_ascii=False, default=str)


def _run_with_timeout(fn, timeout_s: float, timeout_event=None, **kwargs):
    """在独立线程执行工具，超时按失败抛出（避免单个工具卡死拖垮整个会话）。

    注意：Python 线程无法被强杀，超时只是「不再等待」。timeout_event 在超时的同时置位，
    约定支持合作式取消的工具（形参里有 cancel_event，目前是 generate_report）在下一个检查点
    自行退出，避免「已经告诉模型失败、后台线程却继续写库/花钱」的副作用。
    """
    import threading as _th

    box: dict = {}

    def _target():
        try:
            box["ok"] = fn(**kwargs)
        except BaseException as exc:  # noqa: BLE001 - 原样抛回主线程
            box["err"] = exc

    th = _th.Thread(target=_target, daemon=True, name="vid_insights-tool")
    th.start()
    th.join(timeout_s)
    if th.is_alive():
        if timeout_event is not None:
            timeout_event.set()
        raise TimeoutError(f"工具执行超过 {timeout_s:g}s 超时")
    if "err" in box:
        raise box["err"]
    return box.get("ok")


# ======================================================================
# 回答核验（验证层）：最终 answer 里的数字与引文必须能回溯到本轮工具结果。
# 确定性检查、不额外调用模型；结果写进 agent.verify 节点；未通过时退回模型改一次。
# ======================================================================

VERIFY_MAX_RETRIES = 1  # 校验未通过时最多退回模型修改的次数

# 数字两侧不能用 ASCII 字母/数字夹住：避免把 BV1yESgzyEZj 里的 1 当成数据数字（中文相邻不受影响）
_NUM_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9.])-?\d[\d,]*(?:\.\d+)?\s*(?:万|亿)?%?(?![A-Za-z0-9])")
_DATE_RE = re.compile(r"\d{4}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}\s*日?")
_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_LIST_MARK_RE = re.compile(r"(?m)^\s*\d+[.)、]\s*")
_QUOTE_RE = re.compile(r"[「“『]([^「」“”『』\n]{4,})[」”』]")


def _parse_num_token(tok: str) -> float | None:
    """把 "3.2 万" / "45.2%" / "1,234" 这类文本数字换算成可比较的 float。"""
    t = tok.strip().replace(",", "").replace(" ", "")
    if t.endswith("%"):
        t = t[:-1]
    mult = 1.0
    if t.endswith("万"):
        mult, t = 10000.0, t[:-1]
    elif t.endswith("亿"):
        mult, t = 100000000.0, t[:-1]
    try:
        return float(t) * mult
    except ValueError:
        return None


def _numbers_from_text(text: str) -> list[tuple[str, float]]:
    """提取文本里的数字（先去掉日期、时间、列表序号等结构噪声，避免误报）。"""
    t = _DATE_RE.sub(" ", text or "")
    t = _TIME_RE.sub(" ", t)
    t = _LIST_MARK_RE.sub("", t)
    out: list[tuple[str, float]] = []
    for m in _NUM_TOKEN_RE.finditer(t):
        raw = m.group(0).strip()
        v = _parse_num_token(raw)
        if v is not None:
            out.append((raw, v))
    return out


def _evidence_numbers(evidence: list[dict]) -> set[float]:
    """收集本轮成功工具结果里出现过的全部数值（含评论正文里写的数字）。"""
    vals: set[float] = set()
    for item in evidence or []:
        text = json.dumps(item.get("result"), ensure_ascii=False, default=str)
        for _, v in _numbers_from_text(text):
            vals.add(v)
    return vals


def _derived_values(values: set[float]) -> list[float]:
    """工具结果能直接推出来的值：和 / 差 / 均值 / 占比 / 翻倍、折半、四舍五入。返回升序列表。"""
    vals = sorted(v for v in values if v == v)[:200]  # 去掉 NaN，控制组合规模
    out = set(vals)
    for v in vals:
        out.update({round(v, 1), round(v, 2), v * 2, v / 2})
    for i, a in enumerate(vals):
        for b in vals[i + 1:]:
            out.add(a + b)
            out.add(abs(a - b))
            out.add((a + b) / 2)
            if a:
                out.add(b / a * 100)
            if b:
                out.add(a / b * 100)
    return sorted(out)


def _number_matches(v: float, allowed: list[float]) -> bool:
    """在升序的允许值里二分找最近值；容差 = 1% 相对 或 0.05 绝对（覆盖四舍五入误差）。"""
    import bisect

    i = bisect.bisect_left(allowed, v)
    tol = max(0.05, abs(v) * 0.01)
    for j in (i - 1, i):
        if 0 <= j < len(allowed) and abs(allowed[j] - v) <= tol:
            return True
    return False


def _quote_in_evidence(quote: str, evidence_text: str) -> bool:
    """引文去空白后应能在本轮工具结果里找到；用「…」省略的按段分别核对。"""
    q = re.sub(r"\s+", "", quote or "")
    ev = re.sub(r"\s+", "", evidence_text or "")
    if not q:
        return True
    parts = [p for p in re.split(r"…+|\.{3,}", q) if len(p) >= 4]
    if not parts:
        return q in ev
    return all(p in ev for p in parts)


def verify_answer(answer: str, evidence: list[dict]) -> dict:
    """回答核验：数字能否在本轮工具结果里找到（或由它们算出）？引号里的原话是否真在结果里？

    返回 {"status": "ok" | "failed" | "skipped", "issues": [...], ...}。
    - skipped：本轮没有成功的工具调用（闲聊），或有工具证据但回答里没有可核对的数字/引文；
    - failed：有数字或引文找不到出处（issues 给出具体项，供退回修改与 Trace 展示）。
    """
    answer = answer or ""
    if not evidence:
        return {
            "status": "skipped", "issues": [],
            "numbers_checked": 0, "numbers_matched": 0, "numbers_unmatched": [],
            "quotes_checked": 0, "quotes_unmatched": [],
            "source_mentioned": False, "evidence_tools": [],
            "reason": "本轮没有成功的工具调用，无证据可核",
        }

    nums = _numbers_from_text(answer)
    allowed = _derived_values(_evidence_numbers(evidence))
    unmatched = [raw for raw, v in nums if not _number_matches(v, allowed)]
    ev_text = " ".join(json.dumps(item.get("result"), ensure_ascii=False, default=str) for item in evidence)
    quotes = [m.group(1) for m in _QUOTE_RE.finditer(answer)]
    bad_quotes = [q for q in quotes if not _quote_in_evidence(q, ev_text)]

    issues = [f"数字 {raw} 在本轮工具结果里找不到出处" for raw in unmatched[:8]]
    issues += [f"引文「{q[:40]}」在本轮工具结果里找不到原文" for q in bad_quotes[:3]]
    status = "failed" if issues else ("ok" if (nums or quotes) else "skipped")

    return {
        "status": status,
        "issues": issues,
        "numbers_checked": len(nums),
        "numbers_matched": len(nums) - len(unmatched),
        "numbers_unmatched": unmatched[:8],
        "quotes_checked": len(quotes),
        "quotes_unmatched": [q[:60] for q in bad_quotes[:3]],
        "source_mentioned": bool(re.search(r"(数据来源|来源[:：]|根据.{0,8}(数据|工具|快照|统计))", answer)),
        "evidence_tools": sorted({str(item.get("tool")) for item in evidence}),
        "reason": "回答里没有可核对的数字或引文" if status == "skipped" else "",
    }


def _verify_retry_prompt(verification: dict) -> str:
    lines = "\n".join(f"- {x}" for x in verification.get("issues", [])[:6])
    return (
        "自动校验未通过：回答里的数字/引文必须能在本轮工具结果里找到出处。\n"
        f"{lines}\n"
        "请只依据上面工具真实返回的数据，重新输出最终 answer（仍然只输出一个 JSON 对象："
        '{"thought": "…", "answer": "…"}）；找不到出处的数字或引文请删掉，数据不足就如实说明。'
    )


def _annotate_unverified(answer: str, verification: dict) -> str:
    issues = "；".join(verification.get("issues", [])[:3])
    return f"{answer}\n\n> ⚠️ 自动校验未通过：{issues}。以上内容请以 Trace 里工具返回的原始数据为准。"


def _fallback_answer(tool_calls: list[dict], reason: str) -> str:
    """预算耗尽仍拿不到模型答案时，用已执行的工具调用合成诚实的兜底回答（不编造结论）。"""
    ran = "；".join(f"{tc['tool']}({json.dumps(tc['arguments'], ensure_ascii=False)})" for tc in tool_calls) or "无"
    return f"抱歉，{reason}，这次没能给出最终结论。已执行的查询：{ran}。你可以在 Trace 里查看每次查询的原始结果。"


def _digest_line(content: str) -> list[str]:
    """把一条历史消息压成一行摘要；返回 0~2 行（调用行 + 结果行）。"""
    text = content or ""
    try:
        d = json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError):
        d = None
    if isinstance(d, dict) and "action" in d:
        act = d.get("action") or {}
        return [f"调用 {act.get('tool')}({json.dumps(act.get('arguments', {}), ensure_ascii=False)})"]
    if isinstance(d, dict) and "result" in d:
        res = d["result"]
        if isinstance(res, str):
            # _tool_result_feedback 对超长结果会把 result 再序列化成字符串
            res_text = res
        else:
            res_text = json.dumps(res, ensure_ascii=False, default=str)
        res_text = re.sub(r"\s+", " ", res_text).strip()
        return [f"  → 结果：{res_text[:180]}{'…' if len(res_text) > 180 else ''}"]
    if isinstance(d, dict) and "error" in d:
        return [f"  → 错误：{str(d.get('error'))[:160]}"]
    flat = re.sub(r"\s+", " ", text).strip()
    return [flat[:140] + ("…" if len(flat) > 140 else "")]


def _hist_est_tokens(text: str) -> int:
    """粗略估算 token：中文约 1 字 1.4 token，其余按 4 字符 1 token。只用于 Trace 展示与预算判断。"""
    s = str(text or "")
    cjk = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u303f" or "\uff00" <= ch <= "\uffef")
    other = len(s) - cjk
    return int(cjk * 1.4 + other / 4)


def build_history_context(history: list[dict] | None, budget_chars: int = HISTORY_CHAR_BUDGET, max_turns: int = HISTORY_MAX_TURNS) -> tuple[list[dict], dict]:
    """把同一会话的历史整理成模型上下文。

    规则（按优先级）：
      1. 全部来回都带，不按条数丢弃；只保留 user / assistant 角色与非空内容；
      2. 超出回看上限时，从最早的来回开始丢（防御性，正常使用不会触发）；
      3. 总字符超过 budget_chars 时：从**最早的来回**开始折叠成一条摘要（每个提问原样保留、回答保留开头要点），
         较新的来回保持完整原文；摘要只占一小段固定预算，其余给最近的原文；
      4. 单条超长消息（> HISTORY_MSG_MAX_CHARS）只保留开头并注明已截断；正常回答（Markdown 表格等）完整保留。
    返回 (messages, stats)。messages 形如 [{"role": "user"|"assistant", "content": str}, ...]，按时间正序。
    """
    turns: list[tuple[str, str]] = []
    cur_q: str | None = None
    for h in history or []:
        if not isinstance(h, dict):
            continue
        role = h.get("role")
        content = str(h.get("content") or "").strip()
        if not content or role not in ("user", "assistant"):
            continue
        if role == "user":
            if cur_q is not None:
                turns.append((cur_q, ""))  # 上一问没有拿到回答（出错 / 被停止）：仍保留提问
            cur_q = content
        else:
            turns.append((cur_q or "", content))
            cur_q = None
    if cur_q is not None:
        turns.append((cur_q, ""))

    dropped = max(0, len(turns) - max_turns)
    turns = turns[dropped:]
    total_in = sum(len(q) + len(a) for q, a in turns)

    def clip(text: str) -> str:
        if len(text) <= HISTORY_MSG_MAX_CHARS:
            return text
        return text[:HISTORY_MSG_MAX_CHARS] + "\n…（回答过长，已截断；如需完整内容请让助手重新给出）"

    def digest(q: str, a: str) -> str:
        q1 = re.sub(r"\s+", " ", q).strip()
        q1 = q1 if len(q1) <= 140 else q1[:140] + "…"
        a1 = re.sub(r"[#*`>|\-]+", " ", a)
        a1 = re.sub(r"\s+", " ", a1).strip()
        if len(a1) > HISTORY_FOLDED_ANSWER_CHARS:
            a1 = a1[:HISTORY_FOLDED_ANSWER_CHARS] + "…"
        return f"- 用户问：{q1}\n  助手答：{a1 or '（没有回答）'}"

    # 先算「全部保留原文」是否超预算；摘要本身也计入预算
    raw_len = sum(len(clip(q)) + len(clip(a)) for q, a in turns)
    folded: list[str] = []
    kept = list(turns)
    if raw_len > budget_chars and len(turns) > 1:
        digest_budget = int(budget_chars * 0.35)  # 摘要最多占 35%，其余留给最近的原文
        while len(kept) > 1 and raw_len + sum(len(x) for x in folded) + 60 > budget_chars:
            q, a = kept.pop(0)
            raw_len -= len(clip(q)) + len(clip(a))
            folded.append(digest(q, a))
        if sum(len(x) for x in folded) > digest_budget:
            # 摘要太长：把已折叠的旧来回再压成一行（只保留提问），把预算留给最近的原文
            ws = re.compile(r"\s+")
            folded = [f"- 问过：{ws.sub(' ', q).strip()[:60]}" for q, _ in turns[: len(folded)]]
            # 压缩摘要后若仍超预算，继续折叠更多较早的来回（同样只留一行提问）
            while len(kept) > 1 and raw_len + sum(len(x) for x in folded) + 60 > budget_chars:
                q, a = kept.pop(0)
                raw_len -= len(clip(q)) + len(clip(a))
                folded.append(f"- 问过：{ws.sub(' ', q).strip()[:60]}")

    msgs: list[dict] = []
    if folded:
        head = "[历史对话摘要] 以下是本次会话中更早的提问与回答要点（原文已省略，供延续上下文参考；如需细节可请用户确认或重新查询）："
        msgs.append({"role": "user", "content": head + "\n" + "\n".join(folded)})
    for q, a in kept:
        if q:
            msgs.append({"role": "user", "content": clip(q)})
        if a:
            msgs.append({"role": "assistant", "content": clip(a)})

    stats = {
        "turns_total": len(turns) + dropped,
        "turns_dropped": dropped,
        "turns_folded": len(folded),
        "turns_kept_verbatim": len(kept),
        "messages_in": len(history or []),
        "messages_out": len(msgs),
        "chars_in": total_in,
        "chars_out": sum(len(m["content"]) for m in msgs),
        "est_tokens_out": _hist_est_tokens("".join(m["content"] for m in msgs)),
        "char_budget": budget_chars,
        "folded_preview": folded[:3],
    }
    return msgs, stats


def _compress_history(region: list[dict]) -> tuple[list[dict], dict]:
    """把 region 里最早的若干条消息折叠为一段摘要，只保留最近 KEEP_RECENT 条原文。返回 (新 region, 统计)。"""
    old, keep = region[:-KEEP_RECENT], region[-KEEP_RECENT:]
    lines: list[str] = []
    for m in old:
        content = m.get("content", "")
        if m.get("role") == "user" and content.startswith("[历史已压缩]"):
            # 已经压缩过的摘要：保留其中的记录行，继续合并
            for ln in content.splitlines()[1:]:
                if ln.strip():
                    lines.append(ln.rstrip())
            continue
        lines.extend(_digest_line(content))
    digest_text = "[历史已压缩] 以下为更早的查询记录摘要（原始工具结果已省略；如需精确数据请重新调用工具查询）：\n" + "\n".join(lines)
    new_region = [{"role": "user", "content": digest_text}] + keep
    stats = {
        "folded_messages": len(old),
        "kept_messages": len(keep),
        "before_messages": len(region),
        "after_messages": len(new_region),
        "removed_chars": max(0, sum(len(m.get("content", "")) for m in old) - len(digest_text)),
        "digest_chars": len(digest_text),
    }
    return new_region, stats


def ask(
    question: str,
    work_pk: int | None = None,
    model: str | None = None,
    chat_fn=None,
    max_rounds: int | None = None,
    max_tokens_total: int | None = None,
    history: list[dict] | None = None,
    emit=None,
    cancel_event=None,
) -> dict:
    """跑一次 Agent 会话。

    - chat_fn 可注入以便离线测试；线上用 llm.chat；
    - history 是同一会话之前的轮次 [{"role": "user"|"assistant", "content": str}]，用于多轮追问；
    - emit(event: dict) 会在每个节点开始/结束、每轮思考、每次工具调用、最终回答时被同步调用（供 SSE 实时推送）；
    - cancel_event（threading.Event）置位后，正在等待的模型调用返回时会中止会话并如实记入 Trace。
    """
    question = (question or "").strip()
    if not question:
        raise ValueError("问题不能为空")
    settings = get_settings()
    # 治理参数：显式传入优先，否则取配置（可观测、可调），最终回落到模块默认值
    if max_rounds is None:
        max_rounds = int(getattr(settings, "agent_max_rounds", MAX_ROUNDS))
    if max_tokens_total is None:
        max_tokens_total = int(getattr(settings, "agent_max_tokens", MAX_TOKENS_TOTAL))
    tool_timeout_s = float(getattr(settings, "agent_tool_timeout_s", 45.0))
    context_max_bytes = int(getattr(settings, "agent_context_max_bytes", 262144))
    if chat_fn is None:
        if not llm.llm_available(settings):
            raise ValueError("未配置 LLM（.env 里的 VID_INSIGHTS_LLM_* 三项），Agent 无法运行")
        chat_fn = lambda messages, max_tokens: llm.chat(settings, messages, max_tokens=max_tokens, model=model)

    def notify(event: dict) -> None:
        if emit is None:
            return
        try:
            emit(event)
        except Exception:  # 推送失败不能影响 Agent 主流程
            pass

    run_id = new_run_id("agent")
    start_run(run_id, "agent")
    recorder = TraceRecorder(run_id, settings.data_dir, "agent")
    tool_calls: list[dict] = []
    tool_evidence: list[dict] = []  # 本轮成功工具调用的完整结果，供回答核验
    timed_out_tools: set[str] = set()  # 已超时的工具（副作用工具本轮不再重复执行）
    verification: dict | None = None  # 最终回答的核验结果（agent.verify）
    verify_retries = 0
    tokens_total = 0
    rounds_used = 0
    compress_count = 0
    compressed_chars = 0
    loaded_skills: list[skills.Skill] = []
    recalled: list[dict] = []
    saved_memories: list[dict] = []
    intent: dict = {}
    context_pk: int | None = None
    cancelled = False
    model_name = model or settings.llm_model

    notify({"type": "start", "run_id": run_id, "question": question, "model": model_name})

    def begin(name: str, kind: str = "pipeline", parent: int | None = None, detail: str = "", attrs: dict | None = None) -> int:
        nid = recorder.begin(name, kind=kind, parent=parent, detail=detail, attrs=attrs)
        notify({"type": "node", "phase": "begin", "id": nid, "parent": parent, "name": name, "kind": kind, "status": "running", "detail": detail, "attrs": attrs or {}})
        return nid

    def end(nid: int, status: str = "ok", detail: str = "", tokens_in: int = 0, tokens_out: int = 0, attrs: dict | None = None, started: float | None = None) -> None:
        recorder.end(nid, status=status, detail=detail, tokens_in=tokens_in, tokens_out=tokens_out, attrs=attrs)
        ms = int((time.monotonic() - started) * 1000) if started is not None else 0
        notify({"type": "node", "phase": "end", "id": nid, "status": status, "detail": detail, "ms": ms, "tokens_in": tokens_in, "tokens_out": tokens_out, "attrs": attrs or {}})

    try:
        # ① 意图识别（规则预处理：识别 BV 号 / 限定作品 / 命中关键词，如实记录）
        node = begin("agent.intent", kind="pipeline", attrs={"question": question[:120]})
        t_node = time.monotonic()
        intent = {
            "matched_bv": None,
            "context_work_pk": work_pk,
            "keywords": [k for k in KEYWORD_HINTS if k in question],
            "history_turns": len(history or []),
        }
        bv = BV_RE.search(question)
        if bv:
            intent["matched_bv"] = bv.group(0)
            with session_scope() as session:
                w = session.execute(select(Work).where(Work.work_id == bv.group(0))).scalar_one_or_none()
                if w:
                    intent["context_work_pk"] = intent["context_work_pk"] or w.id
                    intent["context_title"] = w.title[:60]
                else:
                    intent["bv_in_db"] = False
        if intent["context_work_pk"]:
            try:
                w = _work_exists(intent["context_work_pk"])
                intent["context_title"] = w.title[:60]
            except ValueError:
                intent["context_work_pk"] = None
        detail = f"上下文作品 pk={intent['context_work_pk']}" if intent["context_work_pk"] else ("识别到 BV 号，但库里没有" if intent["matched_bv"] else "未限定作品")
        if history:
            detail += f" · 携带 {len(history)} 条历史消息"
        end(node, detail=detail, attrs=intent, started=t_node)
        context_pk = intent["context_work_pk"]

        # ② 召回长期记忆（只读本机数据库；没有记忆时如实记录 0 条）
        node = begin("memory.recall", kind="memory", attrs={"query": question[:120], "scope": "全部长期记忆"})
        t_node = time.monotonic()
        recalled = memory.recall(question)
        end(
            node,
            detail=f"召回 {len(recalled)} 条长期记忆" if recalled else "暂无长期记忆，不注入",
            attrs={"recalled": len(recalled), "memories": [{"id": m["id"], "kind": m["kind"], "content": m["content"]} for m in recalled]},
            started=t_node,
        )

        # ③ 路由 Skill（规则打分：命中触发词得 2 分，达到阈值才载入）
        node = begin("skill.route", kind="skill", attrs={"question": question[:120], "threshold": skills.ROUTE_THRESHOLD, "catalog": skills.skill_names()})
        t_node = time.monotonic()
        candidates = skills.route_skills(question)
        selected_names = [c["name"] for c in candidates if c["selected"]][:2]
        loaded_skills = [s for s in (skills.get_skill(n) for n in selected_names) if s is not None]
        end(
            node,
            detail=(f"命中 {len(loaded_skills)} 个 Skill：" + "、".join(s.title for s in loaded_skills)) if loaded_skills else "未命中 Skill，按通用规则处理",
            attrs={"candidates": candidates, "selected": selected_names},
            started=t_node,
        )

        # ④ 读取 Skill：把命中的方法论原文载入提示词（没命中则记一个 skipped 节点，图上能看出「这一步考虑过但不需要」）
        hits_by_name = {c["name"]: c["hits"] for c in candidates}
        if loaded_skills:
            for sk in loaded_skills:
                node = begin(
                    "skill.load",
                    kind="skill",
                    attrs={"skill": sk.name, "title": sk.title, "version": sk.version, "triggers_hit": hits_by_name.get(sk.name, []), "tools": list(sk.tools), "source": f"pipeline/skills/{Path(sk.path).name}"},
                )
                t_node = time.monotonic()
                end(node, detail=f"「{sk.title}」方法论已载入提示词 · {len(sk.body)} 字符", attrs={"skill_chars": len(sk.body), "body_preview": sk.body[:280]}, started=t_node)
        else:
            node = begin("skill.load", kind="skill", attrs={"skill": None, "reason": "没有 Skill 的触发词命中问题"})
            recorder.end(node, status="skipped", detail="不载入方法论")
            notify({"type": "node", "phase": "end", "id": node, "status": "skipped", "detail": "不载入方法论", "ms": 0, "tokens_in": 0, "tokens_out": 0, "attrs": {"reason": "no_skill_matched"}})

        # ⑤ 读取工具集：有 Skill 时用其声明的工具白名单，否则给全部工具
        allowed_tools = _merge_tool_whitelist(loaded_skills)
        allowed_names = [t["name"] for t in allowed_tools]
        node = begin(
            "agent.load_tools",
            kind="pipeline",
            attrs={"tools": allowed_names, "all_tools": [t["name"] for t in TOOLS], "whitelisted": bool(loaded_skills), "max_rounds": max_rounds, "max_tokens_total": max_tokens_total},
        )
        t_node = time.monotonic()
        system_prompt = build_system_prompt(loaded_skills, allowed_tools)
        if recalled:
            system_prompt += "\n\n## 用户长期记忆（跨会话保留，供个性化回答参考；与事实冲突时以工具返回的数据为准）\n" + "\n".join(f"- [{m['kind']}] {m['content']}" for m in recalled)
        end(
            node,
            detail=f"{len(allowed_tools)} 个工具就绪" + ("（Skill 白名单）" if loaded_skills else ""),
            attrs={"tools_chars": len(_tools_prompt(allowed_tools)), "prompt_chars": len(system_prompt)},
            started=t_node,
        )

        # ⑥ 历史上下文：全部来回按字符预算整理（超出时最早的折叠为摘要，较新的保留原文），不再硬截断 8 条
        history_msgs, hist_stats = build_history_context(history)
        history_node = begin(
            "agent.load_history",
            kind="pipeline",
            attrs={
                "history_turns": hist_stats["turns_total"],
                "turns_folded": hist_stats["turns_folded"],
                "turns_kept_verbatim": hist_stats["turns_kept_verbatim"],
                "messages_in": hist_stats["messages_in"],
                "messages_out": hist_stats["messages_out"],
                "chars_in": hist_stats["chars_in"],
                "chars_out": hist_stats["chars_out"],
                "est_tokens_out": hist_stats["est_tokens_out"],
                "char_budget": HISTORY_CHAR_BUDGET,
                "token_budget": HISTORY_TOKEN_BUDGET,
            },
        )
        if not hist_stats["turns_total"]:
            hist_detail = "新会话，暂无历史上下文"
        elif hist_stats["turns_folded"]:
            hist_detail = f"共 {hist_stats['turns_total']} 个来回：最近 {hist_stats['turns_kept_verbatim']} 个保留原文，更早 {hist_stats['turns_folded']} 个折叠为摘要 · 约 {hist_stats['est_tokens_out']} tokens"
        else:
            hist_detail = f"全部 {hist_stats['turns_total']} 个来回原文带入 · 约 {hist_stats['est_tokens_out']} tokens"
        end(history_node, detail=hist_detail, attrs=hist_stats, started=time.monotonic())
        intent["history_turns"] = hist_stats["turns_total"]
        user_content = f"用户提问：{question}" + (f"\n（问题可能围绕作品 pk={context_pk}：{intent.get('context_title', '')}）" if context_pk else "")
        messages: list[dict] = [{"role": "system", "content": system_prompt}, *history_msgs, {"role": "user", "content": user_content}]
        # ⑦ 上下文预算与执行策略（治理可观测）：字符/字节双口径，超限直接拒绝，不截断证据
        context_bytes = len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))
        policy_node = begin(
            "agent.policy",
            kind="pipeline",
            detail="执行策略快照",
            attrs={
                "model": model_name,
                "max_rounds": max_rounds,
                "max_tokens_total": max_tokens_total,
                "tool_timeout_s": tool_timeout_s,
                "context_max_bytes": context_max_bytes,
                "context_bytes": context_bytes,
                "context_bytes_ratio": round(context_bytes / context_max_bytes * 100, 1) if context_max_bytes else None,
                "history_char_budget": HISTORY_CHAR_BUDGET,
                "feedback_max_chars": FEEDBACK_MAX_CHARS,
                "allowed_tools": [t["name"] for t in allowed_tools],
                "skills": [s.name for s in loaded_skills],
                "history_turns": hist_stats["turns_total"],
            },
        )
        if context_bytes > context_max_bytes:
            end(policy_node, status="failed", detail=f"上下文 {context_bytes} 字节超过上限 {context_max_bytes}",
                attrs={"error": "MODEL_CONTEXT_TOO_LARGE", "context_bytes": context_bytes}, started=time.monotonic())
            raise ValueError(
                f"MODEL_CONTEXT_TOO_LARGE：本次上下文 {context_bytes} 字节超过上限 {context_max_bytes} 字节。"
                "请缩短问题或开启新会话（历史已超出预算时会自动折叠，但必要内容仍超限则拒绝发送，避免截断证据）。"
            )
        end(policy_node, detail=f"{context_bytes} 字节 / {context_max_bytes} 字节（{round(context_bytes / context_max_bytes * 100, 1)}%）", attrs={"context_bytes": context_bytes}, started=time.monotonic())
        region_start = 1 + len(history_msgs) + 1  # 当前提问之后才是本轮的「思考 ↔ 工具」往返
        compress_from = region_start  # 本轮的上下文压缩只折叠「本轮更早的往返」；历史对话已由 build_history_context 整理好
        parse_fails = 0
        final_answer = ""
        forced = False

        while True:
            # 上下文硬上限复核：agent.policy 只在进循环前测过一次，工具反馈会让 messages 继续增长。
            # 每轮发送前重新测量；超限先折叠本轮较早往返，仍超限就停止（不截断证据）。
            context_now = len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))
            if context_now > context_max_bytes:
                region = messages[compress_from:]
                if len(region) >= KEEP_RECENT + 2:
                    new_region, cstats = _compress_history(region)
                    messages[compress_from:] = new_region
                    compress_from += 1
                    compress_count += 1
                    compressed_chars += cstats["removed_chars"]
                    cnode = begin("agent.compress", kind="pipeline", attrs={"round": rounds_used + 1, "reason": "context_over_limit", **cstats})
                    end(cnode, detail=f"上下文 {context_now} 字节超限 → 折叠 {cstats['folded_messages']} 条较早消息", attrs={"compressed_chars_total": compressed_chars}, started=time.monotonic())
                    context_now = len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))
            if context_now > context_max_bytes:
                stop_node = begin("agent.context_stop", kind="pipeline", attrs={"context_bytes": context_now, "context_max_bytes": context_max_bytes, "rounds_used": rounds_used, "error": "MODEL_CONTEXT_TOO_LARGE"})
                end(stop_node, status="failed", detail=f"上下文 {context_now} 字节超过上限 {context_max_bytes}，停止本轮会话", started=time.monotonic())
                final_answer = _fallback_answer(tool_calls, f"上下文 {context_now} 字节超过上限 {context_max_bytes}")
                break
            rounds_used += 1
            rounds_left = max_rounds - rounds_used + 1
            tokens_left = max_tokens_total - tokens_total
            node = begin(
                "agent.think",
                kind="llm",
                detail=f"第 {rounds_used} 轮" + ("（预算耗尽，强制作答）" if forced else ""),
                attrs={"round": rounds_used, "model": model_name, "rounds_left": rounds_left, "tokens_left": tokens_left, "forced": forced, "history_messages": len(messages), "context_bytes": context_now},
            )
            t0 = time.monotonic()
            notify({"type": "thinking", "round": rounds_used, "forced": forced})
            try:
                text, usage = chat_fn(messages, THINK_MAX_TOKENS)
            except Exception as exc:
                end(node, status="failed", detail=str(exc)[:160], attrs={"error": type(exc).__name__, "latency_ms": int((time.monotonic() - t0) * 1000)}, started=t0)
                final_answer = "抱歉，模型服务暂时不可用，这次没能完成分析。请稍后重试（本次 Trace 已记录失败原因）。"
                break
            if cancel_event is not None and cancel_event.is_set():
                # 前端已断开（刷新 / 关页面）：如实记录取消，不再继续消耗 Token
                end(node, status="failed", detail="已取消：客户端请求停止，本轮思考返回后不再继续", attrs={"error": "cancelled", "latency_ms": int((time.monotonic() - t0) * 1000)}, started=t0)
                final_answer = "（会话已取消：前端已断开连接）"
                cancelled = True
                break
            usage = usage or {}
            tin, tout = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
            tokens_total += tin + tout
            latency_ms = int((time.monotonic() - t0) * 1000)
            try:
                data = _extract_json(text)
            except (ValueError, json.JSONDecodeError) as exc:
                # 降级救援：模型输出了带 Markdown 的长文（内容通常是对的，只是没包 JSON 外壳）。
                # 第一次失败 → 直接把全文当作 answer 使用（标注 degraded）；
                # 只有空输出或连续两次失败才真正中断。
                salvaged = (text or "").strip()
                if salvaged and parse_fails == 0 and not salvaged.lstrip().startswith("{"):
                    end(node, status="ok", detail="输出非 JSON，已降级为直接回答", tokens_in=tin, tokens_out=tout,
                        attrs={"latency_ms": latency_ms, "degraded": True, "raw": (text or "")[:200]}, started=t0)
                    parse_fails = 1
                    final_answer = _answer_text(salvaged[:4000])
                    notify({"type": "answer", "round": rounds_used, "degraded": True})
                    break
                end(node, status="failed", detail=str(exc)[:160], tokens_in=tin, tokens_out=tout, attrs={"latency_ms": latency_ms, "raw": (text or "")[:200]}, started=t0)
                parse_fails += 1
                if parse_fails >= 2:
                    final_answer = "抱歉，模型连续两次输出都无法解析，这次分析中断。Trace 里有原始输出可排查。"
                    break
                messages.append({"role": "assistant", "content": (text or "")[:400]})
                messages.append({"role": "user", "content": "你上一条输出不是合法 JSON 或不是对象。请严格只输出一个 JSON 对象（thought + action 或 thought + answer）。"})
                notify({"type": "thinking", "round": rounds_used, "retrying": True, "error": str(exc)[:120]})
                continue
            parse_fails = 0  # 只有解析成功才清零（旧版在解析前清零导致「连续两次失败」永远不触发）

            thought = str(data.get("thought", ""))
            if "answer" in data:
                candidate = _answer_text(data["answer"])
                end(node, detail="决定作答", tokens_in=tin, tokens_out=tout, attrs={"thought": thought, "latency_ms": latency_ms, "answer_chars": len(candidate)}, started=t0)
                notify({"type": "thought", "round": rounds_used, "thought": thought, "decision": "answer", "latency_ms": latency_ms, "tokens_in": tin, "tokens_out": tout})

                # 回答核验（验证层）：数字 / 引文必须能在本轮工具结果里找到出处，不过就退回模型改一次
                verification = verify_answer(candidate, tool_evidence)
                v_status = {"ok": "ok", "failed": "failed"}.get(verification["status"], "skipped")
                v_detail = {
                    "ok": f"通过：核对 {verification['numbers_checked']} 个数字、{verification['quotes_checked']} 段引文",
                    "failed": "未通过：" + "；".join(verification["issues"][:2]),
                    "skipped": "无需核验（没有工具证据，或回答里没有可核对的数字/引文）",
                }[verification["status"]]
                vnode = begin("agent.verify", kind="pipeline", attrs={"attempt": verify_retries + 1, **verification})
                end(vnode, status=v_status, detail=v_detail[:200], attrs={"attempt": verify_retries + 1, **verification}, started=time.monotonic())
                if verification["status"] == "failed" and verify_retries < VERIFY_MAX_RETRIES and rounds_used < max_rounds and tokens_total < max_tokens_total:
                    verify_retries += 1
                    messages.append({"role": "assistant", "content": json.dumps({"thought": thought, "answer": candidate}, ensure_ascii=False)})
                    messages.append({"role": "user", "content": _verify_retry_prompt(verification)})
                    notify({"type": "thinking", "round": rounds_used, "retrying": True, "reason": "verify_failed"})
                    verification = None  # 候选回答作废；最终回答的核验结果由下一轮重新给出
                    continue
                final_answer = candidate
                if verification["status"] == "failed":
                    final_answer = _annotate_unverified(candidate, verification)
                break

            action = data.get("action") or {}
            if not isinstance(action, dict):
                action = {}
            tool_name = str(action.get("tool", ""))
            arguments = action.get("arguments") or {}
            if not isinstance(arguments, dict):
                arguments = {}
            end(node, detail=f"决定调用 {tool_name}" if tool_name else "无效 action", tokens_in=tin, tokens_out=tout, attrs={"thought": thought, "action": action, "latency_ms": latency_ms}, started=t0)
            notify({"type": "thought", "round": rounds_used, "thought": thought, "decision": "action", "tool": tool_name, "arguments": arguments, "latency_ms": latency_ms, "tokens_in": tin, "tokens_out": tout})

            # 重复调用检测：同一工具+相同参数连续 3 次，模型显然在兜圈，注入提醒
            def _sig(tc):
                return json.dumps([tc["tool"], tc["arguments"]], ensure_ascii=False, sort_keys=True)

            recent = [_sig(t) for t in tool_calls[-2:]]
            if len(recent) == 2 and recent[0] == recent[1] and _sig({"tool": tool_name, "arguments": arguments}) == recent[0]:
                node_rep = begin("agent.repeat_stop", kind="pipeline", attrs={"tool": tool_name, "arguments": arguments})
                end(node_rep, detail="检测到重复调用同一工具", attrs={"repeats": 3}, started=time.monotonic())
                messages.append({"role": "user", "content": "你已经连续多次调用同一工具且参数相同，结果不会变化。请立即基于已获取的信息给出 answer；如果用户的问题不明确（如只是打招呼），直接友好回应并引导用户提出具体问题。"})
                forced = True
                continue
            if forced:
                # 强制作答轮里模型仍想调工具：不再执行（预算已尽），用已收集数据合成兜底回答
                final_answer = _fallback_answer(tool_calls, "预算耗尽，模型在强制作答轮仍试图调用工具")
                break

            # ⑦ 工具调用节点（含白名单校验）
            tool_node = begin(f"tool.{tool_name}" if tool_name else "tool.invalid", kind="tool", parent=node, attrs={"tool": tool_name, "arguments": arguments, "round": rounds_used})
            t_tool = time.monotonic()
            feedback: str
            if tool_name not in TOOL_MAP:
                err = f"未知工具 {tool_name}，可用：{', '.join(allowed_names)}"
                end(tool_node, status="failed", detail=err[:120], attrs={"error": "unknown_tool"}, started=t_tool)
                feedback = json.dumps({"error": err}, ensure_ascii=False)
                tool_calls.append({"tool": tool_name, "arguments": arguments, "status": "failed", "round": rounds_used})
                notify({"type": "tool", "round": rounds_used, "name": tool_name, "arguments": arguments, "status": "failed", "error": err, "ms": int((time.monotonic() - t_tool) * 1000)})
            elif tool_name not in allowed_names:
                err = f"工具 {tool_name} 不在本轮 Skill 允许的白名单内，允许：{', '.join(allowed_names)}"
                end(tool_node, status="failed", detail=err[:160], attrs={"error": "tool_not_allowed", "allowed": allowed_names}, started=t_tool)
                feedback = json.dumps({"error": err}, ensure_ascii=False)
                tool_calls.append({"tool": tool_name, "arguments": arguments, "status": "denied", "round": rounds_used})
                notify({"type": "tool", "round": rounds_used, "name": tool_name, "arguments": arguments, "status": "denied", "error": err, "ms": int((time.monotonic() - t_tool) * 1000)})
            elif tool_name in timed_out_tools and TOOL_MAP[tool_name].get("side_effect"):
                err = f"工具 {tool_name} 上一次调用已超时、可能仍在后台收尾，本轮不再重复执行；请基于已有信息作答或如实说明"
                end(tool_node, status="failed", detail=err[:160], attrs={"error": "tool_retry_blocked"}, started=t_tool)
                feedback = json.dumps({"error": err}, ensure_ascii=False)
                tool_calls.append({"tool": tool_name, "arguments": arguments, "status": "blocked", "round": rounds_used})
                notify({"type": "tool", "round": rounds_used, "name": tool_name, "arguments": arguments, "status": "blocked", "error": err, "ms": int((time.monotonic() - t_tool) * 1000)})
            else:
                try:
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError("会话已取消：工具执行前收到停止信号")
                    if tool_name == "generate_report" and "model" not in arguments and model:
                        arguments = {**arguments, "model": model}
                    fn = TOOL_MAP[tool_name]["fn"]
                    timeout_event = threading.Event()
                    call_kwargs = dict(arguments)
                    if "cancel_event" in inspect.signature(fn).parameters:
                        # 约定：支持合作式取消的工具在超时后由 timeout_event 通知，在下一个检查点退出
                        call_kwargs["cancel_event"] = timeout_event
                    attempts = 0
                    while True:
                        attempts += 1
                        try:
                            result = _run_with_timeout(fn, tool_timeout_s, timeout_event=timeout_event, **call_kwargs)
                            break
                        except Exception as exc:  # 限流类错误重试一次，其余直接抛出
                            if isinstance(exc, TimeoutError):
                                timed_out_tools.add(tool_name)
                            retriable = bool(getattr(exc, "retriable", False))
                            if retriable and attempts < 2:
                                notify({"type": "tool", "round": rounds_used, "name": tool_name, "arguments": arguments, "status": "retry", "error": str(exc)[:120]})
                                time.sleep(2.0)
                                continue
                            raise
                    feedback = _tool_result_feedback(tool_name, result)
                    rows = len(result) if isinstance(result, list) else None
                    preview = json.dumps(result, ensure_ascii=False, default=str)[:160]
                    result_chars = len(json.dumps(result, ensure_ascii=False, default=str))
                    end(tool_node, detail=preview, attrs={"result_rows": rows, "result_chars": result_chars, "feedback_truncated": result_chars > FEEDBACK_MAX_CHARS, "attempts": attempts}, started=t_tool)
                    tc_rec = {"tool": tool_name, "arguments": arguments, "status": "ok", "round": rounds_used, "ms": int((time.monotonic() - t_tool) * 1000), "result_preview": preview, "result_rows": rows}
                    tool_calls.append(tc_rec)
                    tool_evidence.append({"tool": tool_name, "arguments": arguments, "result": result})
                    notify({"type": "tool", "round": rounds_used, "name": tool_name, "arguments": arguments, "status": "ok", "ms": tc_rec["ms"], "preview": preview, "rows": rows})
                except TypeError as exc:
                    end(tool_node, status="failed", detail=f"参数不合法：{exc}", attrs={"error": "bad_arguments"}, started=t_tool)
                    feedback = json.dumps({"error": f"参数不合法：{exc}; 正确参数：{TOOL_MAP[tool_name]['args']}"}, ensure_ascii=False)
                    tool_calls.append({"tool": tool_name, "arguments": arguments, "status": "bad_arguments", "round": rounds_used})
                    notify({"type": "tool", "round": rounds_used, "name": tool_name, "arguments": arguments, "status": "bad_arguments", "error": str(exc)[:160], "ms": int((time.monotonic() - t_tool) * 1000)})
                except Exception as exc:
                    end(tool_node, status="failed", detail=str(exc)[:120], attrs={"error": type(exc).__name__}, started=t_tool)
                    feedback = json.dumps({"error": str(exc)[:200]}, ensure_ascii=False)
                    tool_calls.append({"tool": tool_name, "arguments": arguments, "status": "failed", "round": rounds_used})
                    notify({"type": "tool", "round": rounds_used, "name": tool_name, "arguments": arguments, "status": "failed", "error": str(exc)[:160], "ms": int((time.monotonic() - t_tool) * 1000)})
            messages.append({"role": "assistant", "content": json.dumps({"thought": thought, "action": action}, ensure_ascii=False)})
            messages.append({"role": "user", "content": feedback})

            # ⑧ 上下文压缩：服务商按 TPM 限流，历史线性膨胀会撞墙。超过 2 轮后把更早的往返折叠成摘要，保留最近 2 轮原文。
            region = messages[compress_from:]
            if len(region) >= KEEP_RECENT + 2:  # ≥ 3 轮工具往返：折叠更早的，保留最近 2 轮原文
                before_chars = sum(len(m.get("content", "")) for m in region)
                new_region, stats = _compress_history(region)
                messages[compress_from:] = new_region
                # 折叠后的摘要算作「较早往返」的一部分，下一次压缩会把它与更多旧往返再合并，最近 KEEP_RECENT 条始终保留原文
                compress_from += 1
                compress_count += 1
                compressed_chars += stats["removed_chars"]
                cnode = begin("agent.compress", kind="pipeline", attrs={"round": rounds_used, **stats, "before_chars": before_chars})
                end(
                    cnode,
                    detail=f"折叠 {stats['folded_messages']} 条较早消息 → 保留最近 {stats['kept_messages'] // 2} 轮原文 · 节省 {stats['removed_chars']} 字符",
                    attrs={"compressed_chars_total": compressed_chars},
                    started=time.monotonic(),
                )

            # ⑨ 预算检查
            if rounds_used >= max_rounds or tokens_total >= max_tokens_total:
                bnode = begin(
                    "agent.budget_stop",
                    kind="pipeline",
                    attrs={"max_rounds": max_rounds, "max_tokens_total": max_tokens_total, "rounds_used": rounds_used, "tokens_used": tokens_total},
                )
                end(bnode, detail="预算耗尽，要求模型立即作答", attrs={"reason": "rounds" if rounds_used >= max_rounds else "tokens"}, started=time.monotonic())
                forced = True
                messages.append({"role": "user", "content": "轮次/Token 预算已用尽：请立即基于以上已获取的信息给出 answer，不要再调用工具。"})

        if not final_answer and forced:
            final_answer = _fallback_answer(tool_calls, "预算耗尽")

        if not final_answer:
            final_answer = "抱歉，这次分析没有得出结论，请查看 Trace 排查。"

        # ⑩ 提取长期记忆：只认用户明确表达的偏好/身份/关注对象，不偷偷记录
        node = begin("memory.write", kind="memory", attrs={"question": question[:120], "rule": "仅显式表达（记住…/我是…/我关注…）才写入"})
        t_node = time.monotonic()
        extracted = memory.extract(question, intent.get("context_title"))
        saved_memories = memory.save(extracted, source="agent", work_pk=context_pk)
        end(
            node,
            detail=(f"写入 {len(saved_memories)} 条长期记忆" if saved_memories else ("已存在，未重复写入" if extracted else "本轮无需写入长期记忆")),
            attrs={"extracted": extracted, "saved": saved_memories, "duplicates_skipped": len(extracted) - len(saved_memories)},
            started=t_node,
        )

        # ⑪ 结果交付
        verify_status = (verification or {}).get("status", "none")
        node = begin("agent.answer", kind="pipeline", attrs={"rounds_used": rounds_used, "tool_calls": tool_calls, "answer_chars": len(final_answer), "tokens_used": tokens_total, "context_work_pk": context_pk, "skills_loaded": [s.name for s in loaded_skills], "compressions": compress_count, "verify_status": verify_status})
        end(node, detail=final_answer[:60], status="cancelled" if cancelled else "ok", attrs={"status": "cancelled" if cancelled else "ok"}, started=time.monotonic())
        # run 备注 = 用户问题（列表里一眼看出这条对话问的是什么）+ 轮次统计
        q_short = question.replace("\n", " ")[:36] + ("…" if len(question) > 36 else "")
        note = f"「{q_short}」 · {rounds_used} 轮 · {len(tool_calls)} 次工具调用"
        if loaded_skills:
            note += f" · Skill {len(loaded_skills)} 个"
        if compress_count:
            note += f" · 压缩 {compress_count} 次"
        if verify_status == "failed":
            note += " · 校验未通过"
        if cancelled:
            note = "已取消 · " + note
        run_status = "cancelled" if cancelled else "ok"
        recorder.finish(run_status, note=note)
        finish_run(run_id, run_status, tokens_in=recorder.tokens_in, tokens_out=recorder.tokens_out, note=note)
        result = {
            "cancelled": cancelled,
            "run_id": run_id,
            "question": question,
            "answer": final_answer,
            "rounds": rounds_used,
            "tool_calls": tool_calls,
            "tokens_in": recorder.tokens_in,
            "tokens_out": recorder.tokens_out,
            "intent": intent,
            "skills": [{"name": s.name, "title": s.title} for s in loaded_skills],
            "memories_recalled": len(recalled),
            "memories_saved": saved_memories,
            "compressions": compress_count,
            "verification": verification,
            "history": {
                "turns": hist_stats["turns_total"],
                "folded": hist_stats["turns_folded"],
                "verbatim": hist_stats["turns_kept_verbatim"],
                "messages": hist_stats["messages_out"],
                "est_tokens": hist_stats["est_tokens_out"],
            },
        }
        notify({"type": "answer", "text": final_answer})
        notify({"type": "done", "result": result})
        return result
    except Exception as exc:
        recorder.finish("failed", note=str(exc)[:300])
        finish_run(run_id, "failed", note=str(exc)[:300])
        notify({"type": "error", "message": str(exc)[:300], "run_id": run_id})
        raise


# ======================================================================
# 流式会话：把 ask() 的实时事件通过队列吐给 SSE 生成器
# ======================================================================

_DONE = object()
_ACTIVE_RUNS: dict[str, object] = {}  # run_id -> threading.Event（置位即请求取消）


def cancel_run(run_id: str) -> bool:
    """请求取消一次正在进行的流式会话（幂等）。返回是否找到该会话。"""
    ev = _ACTIVE_RUNS.get(run_id)
    if ev is None:
        return False
    ev.set()
    return True


def ask_stream(
    question: str,
    work_pk: int | None = None,
    model: str | None = None,
    history: list[dict] | None = None,
    max_rounds: int = MAX_ROUNDS,
    max_tokens_total: int = MAX_TOKENS_TOTAL,
    chat_fn=None,
):
    """启动一次会话，返回 (event_queue, cancel_fn)。

    event_queue 里依次是 ask() 通过 emit 推送的事件字典，结束时放哨兵 _DONE；
    若 ask() 抛异常，队列里会先收到 {"type":"error"} 事件再结束（不向上抛，由 SSE 层收尾）。
    cancel_fn() 置位后，正在等待的模型调用返回时会立刻中止并记为 cancelled（客户端断开时用）。
    """
    import queue
    import threading

    q: "queue.Queue[object]" = queue.Queue()
    cancel_event = threading.Event()

    def emit(event: dict) -> None:
        if event.get("type") == "start" and event.get("run_id"):
            _ACTIVE_RUNS[event["run_id"]] = cancel_event
        q.put(event)

    def runner() -> None:
        run_key = None
        try:
            ask(question, work_pk=work_pk, model=model, history=history, max_rounds=max_rounds, max_tokens_total=max_tokens_total, emit=emit, cancel_event=cancel_event, chat_fn=chat_fn)
        except Exception as exc:  # 错误已经通过 emit({"type":"error"}) 推给前端；这里再兜底一次
            if not cancel_event.is_set():
                q.put({"type": "error", "message": str(exc)[:300]})
        finally:
            for k, v in list(_ACTIVE_RUNS.items()):
                if v is cancel_event:
                    _ACTIVE_RUNS.pop(k, None)
            q.put(_DONE)

    t = threading.Thread(target=runner, name="vid_insights-agent-stream", daemon=True)
    t.start()
    return q, cancel_event.set
