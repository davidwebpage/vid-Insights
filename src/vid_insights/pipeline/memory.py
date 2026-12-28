"""长期记忆：跨会话保留用户明确表达的偏好 / 身份 / 关注对象，按需召回并注入提示词。

刻意保持「可解释的规则抽取」：只在用户明确说「记住…」「我更喜欢…」「我是…UP主」时才写入，
不偷偷记录每一句话；写入与召回都会作为 Trace 节点被记录。数据存在本机数据库 agent_memories 表。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from sqlalchemy import func, select

from ..db import session_scope
from ..models import AgentMemory

MAX_MEMORIES = 100  # 超出后淘汰最旧的
RECALL_LIMIT = 6

# 明确的「请记住」类表达 → 整句作为偏好记忆
REMEMBER_RE = re.compile(r"(记住|记一下|请记得|以后都|以后请|以后回答|以后用|我偏好|我更喜欢|我习惯|下次请|下次回答|回答时请|以后别|不要再)")
# 身份自述
IDENTITY_RE = re.compile(
    r"我(?:是|在做|是一名|是一个|目前是|现在做)(.{0,18}?(?:up主|UP主|博主|创作者|运营|学生|老师|新手|小白|产品经理|程序员|开发者|分析师|剪辑师|up|UP))"
)
# 明确的关注对象
FOCUS_RE = re.compile(r"(?:我(?:主要|特别|比较)?(?:关注|喜欢看|想看|在意)|重点看|优先看)(.{2,40})")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def extract(question: str, work_title: str | None = None) -> list[dict]:
    """从用户问题里抽取值得长期记住的信息。只认显式表达，拿不准就不写。"""
    q = (question or "").strip()
    if not q:
        return []
    out: list[dict] = []
    m = REMEMBER_RE.search(q)
    if m:
        content = q if len(q) <= 180 else q[:180] + "…"
        out.append({"kind": "preference", "content": content, "reason": f"命中「{m.group(1)}」"})
    m = IDENTITY_RE.search(q)
    if m and not any(x["kind"] == "identity" for x in out):
        out.append({"kind": "identity", "content": f"用户身份：{m.group(0)[:60]}", "reason": "身份自述"})
    m = FOCUS_RE.search(q)
    if m and work_title and not any(x["kind"] == "focus" for x in out):
        out.append({"kind": "focus", "content": f"关注《{work_title[:40]}》：{m.group(1).strip()[:60]}", "reason": "明确关注对象"})
    return out


def save(items: list[dict], source: str = "agent", work_pk: int | None = None) -> list[dict]:
    """写入记忆（按内容去重），返回真正新增的条目。"""
    added: list[dict] = []
    if not items:
        return added
    with session_scope() as session:
        for it in items:
            content = (it.get("content") or "").strip()
            if not content:
                continue
            exists = session.execute(select(AgentMemory).where(AgentMemory.content == content)).scalar_one_or_none()
            if exists:
                continue
            row = AgentMemory(kind=it.get("kind") or "preference", content=content, source=source, work_pk=work_pk, created_at=_now())
            session.add(row)
            session.flush()
            added.append({"id": row.id, "kind": row.kind, "content": row.content})
        # 超出上限：淘汰最旧的
        total = session.execute(select(func.count(AgentMemory.id))).scalar_one()
        if total > MAX_MEMORIES:
            old = session.execute(select(AgentMemory).order_by(AgentMemory.id.asc()).limit(total - MAX_MEMORIES)).scalars().all()
            for row in old:
                session.delete(row)
    return added


def recall(query: str = "", limit: int = RECALL_LIMIT) -> list[dict]:
    """召回长期记忆：最近的全部参与排序，与当前问题有词面重叠的优先。"""
    with session_scope() as session:
        rows = session.execute(select(AgentMemory).order_by(AgentMemory.id.desc()).limit(MAX_MEMORIES)).scalars().all()
    if not rows:
        return []
    q = (query or "").lower()

    def overlap(text: str) -> int:
        # 中文按二字切片粗匹配，英文数字按词
        grams = set(re.findall(r"[a-z0-9]{2,}", q))
        cjk = re.findall(r"[\u4e00-\u9fff]", q)
        grams |= {a + b for a, b in zip(cjk, cjk[1:])}
        return sum(1 for g in grams if g in text.lower())

    scored = [(overlap(r.content) + (1 if r.kind == "preference" else 0), -r.id, r) for r in rows]
    scored.sort(key=lambda x: (-x[0], -x[1]))
    picked = [r for _, _, r in scored[:limit]]
    picked.sort(key=lambda r: r.id)
    return [
        {"id": r.id, "kind": r.kind, "content": r.content, "created_at": r.created_at.isoformat() if r.created_at else None}
        for r in picked
    ]


def list_all(limit: int = 100) -> list[dict]:
    with session_scope() as session:
        rows = session.execute(select(AgentMemory).order_by(AgentMemory.id.desc()).limit(limit)).scalars().all()
    return [
        {
            "id": r.id,
            "kind": r.kind,
            "content": r.content,
            "source": r.source,
            "work_pk": r.work_pk,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


def forget(memory_id: int) -> bool:
    with session_scope() as session:
        row = session.get(AgentMemory, memory_id)
        if row is None:
            return False
        session.delete(row)
    return True
