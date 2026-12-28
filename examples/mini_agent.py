#!/usr/bin/env python3
"""mini_agent.py — 把 Vid Insights 的 Agent 内核抽出来，换成一个非视频领域的最小示例。

领域换成「个人记账」：4 个工具、2 个 Skill、一份 JSON 长期记忆、一份 Trace JSONL。
除此之外，循环结构、治理边界与真实代码一一对应（真实实现见 src/vid_insights/pipeline/agent.py）：

    本文件                                 真实项目
    ─────────────────────────────────────  ──────────────────────────────────────────────
    ① 工具：tool_* + TOOLS + TOOL_MAP      agent.py 的 tool_* / TOOLS / TOOL_MAP
    ② Skill：front matter + 打分路由        pipeline/skills/__init__.py
    ③ 记忆：memory_extract/save/recall      pipeline/memory.py（这里存 JSON 文件，真实存 SQLite）
    ④ Trace：TraceRecorder + parse_trace    pipeline/trace.py
    ⑤ 上下文：build_history_context         agent.py 的 build_history_context / _compress_history
    ⑥ 主循环：ask()                         agent.py 的 ask()（while True 那段）
    ⑦ 演示：ScriptedModel + 6 个场景         tests/test_agent.py 里的 FakeChat
    ⑧ 真实模型：openai_compatible_chat()     pipeline/llm.py 的 chat()

特点：只依赖 Python 标准库，不需要数据库、不需要 API Key，直接运行看效果：

    python examples/mini_agent.py --demo

想接真实模型（OpenAI 兼容接口）时：

    MINI_AGENT_BASE_URL=https://api.deepseek.com/v1 MINI_AGENT_API_KEY=sk-... MINI_AGENT_MODEL=deepseek-chat \
        python examples/mini_agent.py --live "这个月餐饮花了多少？"

配合 docs/AGENT-DESIGN.md 阅读：先看本文件的 ⑥ ask()，再对照真实 agent.py 的同名阶段。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

# ======================================================================
# ⓪ 配置（对应 settings.py 的 agent_* 与 agent.py 顶部常量）
# ======================================================================

MAX_ROUNDS = 6                 # 单次提问最多「模型思考」轮次
MAX_TOKENS_TOTAL = 48000       # 单次提问入 + 出 Token 预算
THINK_MAX_TOKENS = 500         # 每轮思考的最大输出
FEEDBACK_MAX_CHARS = 700       # 工具结果回传给模型的截断长度（合法 JSON + truncated 标记）
TOOL_TIMEOUT_S = 5.0           # 单次工具调用超时
CONTEXT_MAX_BYTES = 262144     # 发给模型的上下文 UTF-8 字节硬上限，超限直接拒绝
HISTORY_CHAR_BUDGET = 1500     # 历史对话总字符预算（真实项目默认 6000）
HISTORY_KEEP_ANSWER_CHARS = 60 # 折叠旧回答时保留多少字要点
KEEP_RECENT = 4                # 本轮上下文压缩保留的最近消息数（= 最近 2 轮工具往返）
MAX_MEMORIES = 100
RECALL_LIMIT = 6
ROUTE_THRESHOLD = 2            # Skill 路由阈值：命中一个触发词得 2 分

STATE_DIR = Path(tempfile.gettempdir()) / "mini-agent-state"

# 用「用户」视角写清楚模型要输出的协议——和真实 agent.py 的 build_system_prompt 一致
ROLE_PROMPT = """你是一个个人记账助手。只能通过调用工具获取数据，不能自己编造数字。
每一轮只输出一个 JSON 对象，二选一：
1. 调用工具：{"thought": "为什么调用它", "action": {"tool": "工具名", "arguments": {...}}}
2. 给出回答：{"thought": "为什么可以作答了", "answer": "给用户的最终回答"}
工具返回的是真实数据；如果工具报错或结果被截断，按提示调整参数或如实说明。"""


# ======================================================================
# ① 领域数据与工具（对应 agent.py 的 tool_* 函数 + TOOLS + TOOL_MAP）
# ======================================================================

_SEED_LEDGER: list[dict] = [
    {"id": 1, "date": "2026-12-02", "category": "餐饮", "amount": 38.0, "note": "午餐 简餐"},
    {"id": 2, "date": "2026-12-03", "category": "交通", "amount": 12.0, "note": "地铁"},
    {"id": 3, "date": "2026-12-05", "category": "餐饮", "amount": 68.0, "note": "周末火锅 AA"},
    {"id": 4, "date": "2026-12-06", "category": "购物", "amount": 199.0, "note": "冬季手套"},
    {"id": 5, "date": "2026-12-08", "category": "餐饮", "amount": 35.0, "note": "午餐"},
    {"id": 6, "date": "2026-12-10", "category": "娱乐", "amount": 45.0, "note": "电影票"},
    {"id": 7, "date": "2026-12-12", "category": "餐饮", "amount": 88.0, "note": "朋友聚餐"},
    {"id": 8, "date": "2026-12-14", "category": "交通", "amount": 36.0, "note": "打车"},
    {"id": 9, "date": "2026-12-16", "category": "住房", "amount": 1800.0, "note": "房租"},
    {"id": 10, "date": "2026-12-18", "category": "餐饮", "amount": 42.0, "note": "外卖"},
    {"id": 11, "date": "2026-12-20", "category": "购物", "amount": 129.0, "note": "保温杯"},
    {"id": 12, "date": "2026-12-22", "category": "餐饮", "amount": 58.0, "note": "晚餐"},
]
LEDGER: list[dict] = [dict(t) for t in _SEED_LEDGER]  # 内存里的「账本」，真实项目这里是 SQLite


def reset_ledger() -> None:
    """演示用：恢复到种子数据。"""
    LEDGER[:] = [dict(t) for t in _SEED_LEDGER]


def tool_list_transactions(limit: int = 10, month: str | None = None) -> list[dict]:
    """列出最近的交易（可按 YYYY-MM 过滤）。"""
    rows = [t for t in LEDGER if not month or t["date"].startswith(month)]
    rows.sort(key=lambda t: (t["date"], t["id"]), reverse=True)
    return [dict(t) for t in rows[: max(0, int(limit))]]


def tool_sum_by_category(month: str = "2026-12") -> dict:
    """按类别汇总某个月的开销：笔数、总额、各类金额与占比。"""
    rows = [t for t in LEDGER if t["date"].startswith(month)]
    totals: dict[str, float] = {}
    for t in rows:
        totals[t["category"]] = totals.get(t["category"], 0.0) + float(t["amount"])
    total = round(sum(totals.values()), 2)
    return {
        "month": month,
        "count": len(rows),
        "total": total,
        "by_category": [
            {"category": k, "amount": round(v, 2), "share": round(v / total * 100, 1) if total else 0.0}
            for k, v in sorted(totals.items(), key=lambda kv: -kv[1])
        ],
    }


def tool_search_transactions(keyword: str, limit: int = 10) -> dict:
    """按关键词搜索备注或类别。"""
    kw = (keyword or "").strip()
    if not kw:
        raise ValueError("keyword 不能为空")
    hits = [dict(t) for t in LEDGER if kw in t["note"] or kw in t["category"]]
    hits.sort(key=lambda t: t["date"], reverse=True)
    return {"keyword": kw, "count": len(hits), "matches": hits[: max(0, int(limit))]}


def tool_add_transaction(date: str, category: str, amount: float, note: str = "") -> dict:
    """新增一笔消费（唯一的写操作，用来演示工具白名单）。"""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(date or "")):
        raise ValueError("date 需要是 YYYY-MM-DD 格式")
    try:
        amount = float(amount)
    except (TypeError, ValueError) as exc:
        raise ValueError("amount 必须是数字") from exc
    if amount <= 0:
        raise ValueError("amount 必须大于 0")
    row = {"id": max((t["id"] for t in LEDGER), default=0) + 1, "date": date, "category": str(category or "其他"), "amount": round(amount, 2), "note": str(note or "")}
    LEDGER.append(row)
    return {"ok": True, "saved": row, "ledger_count": len(LEDGER)}


TOOLS: list[dict] = [
    {"name": "list_transactions", "desc": "列出最近的交易记录（日期 / 类别 / 金额 / 备注）。不确定有哪些数据时先调用它。", "args": {"limit": "int，可选，默认 10", "month": "str，可选，YYYY-MM"}, "fn": tool_list_transactions},
    {"name": "sum_by_category", "desc": "按类别汇总某个月的开销：笔数、总额、各类金额与占比。", "args": {"month": "str，必填，YYYY-MM"}, "fn": tool_sum_by_category},
    {"name": "search_transactions", "desc": "按关键词搜索交易备注或类别。", "args": {"keyword": "str，必填", "limit": "int，可选，默认 10"}, "fn": tool_search_transactions},
    {"name": "add_transaction", "desc": "新增一笔消费。只有用户明确要求记账时才可用。", "args": {"date": "str，必填 YYYY-MM-DD", "category": "str，必填", "amount": "number，必填，>0", "note": "str，可选"}, "fn": tool_add_transaction},
]
TOOL_MAP = {t["name"]: t for t in TOOLS}


# ======================================================================
# ② Skill：方法论 Markdown + front matter（对应 pipeline/skills/__init__.py）
#    真实项目里每个 Skill 是 skills/ 下的一个 .md 文件；这里内嵌成字符串，方便单文件运行。
#    想新增 Skill：照着写一个带 front matter 的块，塞进 _SKILL_TEXTS 即可，不用改循环。
# ======================================================================

SKILL_TEXTS: list[str] = [
    """---
name: spending_review
title: 月度开销复盘
description: 用户想了解花了多少、开销分布、做复盘或统计时，先汇总再给结论与建议。
triggers: [花了多少, 开销, 花销, 花费, 统计, 复盘, 汇总, 分析一下]
tools: [list_transactions, sum_by_category, search_transactions]
version: 1
---

# 月度开销复盘

1. 先用 sum_by_category(month) 拿到按类别的金额与占比；需要看明细时再调用 list_transactions 或 search_transactions。
2. 回答先给一句结论（总额、最大头），再列 2-3 个关键数字，最后给 1-2 条可执行建议。
3. 口径：金额、笔数、占比一律以工具返回为准，不要自己估算。

## 禁止

- 不要编造没有出现在交易记录里的消费。
- 不要建议用户去借钱或做高风险投资。
""",
    """---
name: record_expense
title: 记一笔账
description: 用户明确要新增一笔消费时，提取日期/类别/金额，只调用写工具。
triggers: [记一笔, 帮我记, 记账, 记下, 新增一笔]
tools: [add_transaction, list_transactions]
version: 1
---

# 记一笔账

1. 从用户的话里提取 date / category / amount / note；用户说「今天」就用当天日期。
2. 只调用 add_transaction 写入；写入成功后用一句话回报这笔记录。
3. 金额不明确时不要猜，改为在 answer 里向用户追问。

## 禁止

- 不要调用汇总类工具，也不要修改已有记录。
""",
]


@dataclass(frozen=True)
class Skill:
    name: str
    title: str
    description: str
    triggers: tuple[str, ...]
    tools: tuple[str, ...]
    version: str
    body: str
    _patterns: tuple[re.Pattern, ...] = field(default=(), repr=False, compare=False)


def _parse_front_matter(text: str) -> tuple[dict, str]:
    """极简 YAML 子集：key: value / key: [a, b, c]，不引入第三方依赖（与真实项目一致）。"""
    if not text.startswith("---"):
        return {}, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text
    meta: dict = {}
    for line in parts[1].strip().splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        value = value.strip()
        if value.startswith("[") and value.endswith("]"):
            meta[key.strip()] = [x.strip() for x in value[1:-1].split(",") if x.strip()]
        else:
            meta[key.strip()] = value
    return meta, parts[2].lstrip("\n")


def _load_skills() -> tuple[Skill, ...]:
    out: list[Skill] = []
    for text in SKILL_TEXTS:
        meta, body = _parse_front_matter(text)
        triggers = tuple(meta.get("triggers") or [])
        out.append(
            Skill(
                name=meta.get("name", ""),
                title=meta.get("title", ""),
                description=meta.get("description", ""),
                triggers=triggers,
                tools=tuple(meta.get("tools") or []),
                version=str(meta.get("version", "1")),
                body=body,
                _patterns=tuple(re.compile(t[3:]) if t.startswith("re:") else re.compile(re.escape(t), re.IGNORECASE) for t in triggers),
            )
        )
    return tuple(out)


SKILLS = _load_skills()


def route_skills(question: str) -> list[dict]:
    """规则打分路由：命中一个触发词 +2 分，达到阈值才选中。零 Token、可解释、可单测。"""
    out: list[dict] = []
    for skill in SKILLS:
        hits = [raw for raw, pat in zip(skill.triggers, skill._patterns) if pat.search(question)]
        out.append({"name": skill.name, "title": skill.title, "score": 2 * len(hits), "hits": hits, "selected": 2 * len(hits) >= ROUTE_THRESHOLD})
    out.sort(key=lambda x: (-x["score"], x["name"]))
    return out


def _merge_tool_whitelist(loaded: list[Skill]) -> list[dict]:
    """Skill 声明的工具白名单取并集；只要载入了 Skill，就始终保留 list_transactions 用于定位数据。"""
    if not loaded:
        return list(TOOLS)
    allowed: list[str] = []
    for sk in loaded:
        for name in sk.tools:
            if name in TOOL_MAP and name not in allowed:
                allowed.append(name)
    if "list_transactions" not in allowed:
        allowed.insert(0, "list_transactions")
    return [t for t in TOOLS if t["name"] in allowed]


# ======================================================================
# ③ 长期记忆（对应 pipeline/memory.py）：只认显式表达，可解释的规则抽取
# ======================================================================

REMEMBER_RE = re.compile(r"(记住|记一下|请记得|以后都|以后请|以后回答|以后用|我偏好|我更喜欢|我习惯|下次请|下次回答|回答时请|以后别|不要再)")
_STRIP_PREFIX_RE = re.compile(r"^(?:请|帮我)?(?:记住|记一下|请记得|记下)[：:，,\s]*")


def memory_extract(question: str) -> list[dict]:
    """从问题里抽取值得长期记住的信息；拿不准就不写（不偷偷记录每一句话）。"""
    q = (question or "").strip()
    if not q or not REMEMBER_RE.search(q):
        return []
    content = _STRIP_PREFIX_RE.sub("", q).strip()
    return [{"kind": "preference", "content": content[:200]}] if content else []


def _memory_path() -> Path:
    return STATE_DIR / "memories.json"


def _memory_rows() -> list[dict]:
    try:
        return json.loads(_memory_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def memory_save(items: list[dict], source: str = "agent") -> list[dict]:
    """写入记忆（按内容去重），返回真正新增的条目。"""
    added: list[dict] = []
    rows = _memory_rows()
    for it in items:
        content = (it.get("content") or "").strip()
        if not content or any(r["content"] == content for r in rows):
            continue
        row = {"id": max((r["id"] for r in rows), default=0) + 1, "kind": it.get("kind") or "preference", "content": content, "source": source, "created_at": _now()}
        rows.append(row)
        added.append({"id": row["id"], "kind": row["kind"], "content": row["content"]})
    rows = rows[-MAX_MEMORIES:]
    _memory_path().parent.mkdir(parents=True, exist_ok=True)
    _memory_path().write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    return added


def memory_recall(query: str = "", limit: int = RECALL_LIMIT) -> list[dict]:
    """召回长期记忆：与当前问题有词面重叠的优先，偏好类加 1 分。"""
    rows = _memory_rows()
    if not rows:
        return []
    q = (query or "").lower()
    grams = set(re.findall(r"[a-z0-9]{2,}", q))
    cjk = re.findall(r"[\u4e00-\u9fff]", q)
    grams |= {a + b for a, b in zip(cjk, cjk[1:])}

    def overlap(text: str) -> int:
        return sum(1 for g in grams if g in text.lower())

    scored = [(overlap(r["content"]) + (1 if r["kind"] == "preference" else 0), r["id"], r) for r in rows]
    scored.sort(key=lambda x: (-x[0], -x[1]))
    picked = sorted((r for _, _, r in scored[:limit]), key=lambda r: r["id"])
    return [{"id": r["id"], "kind": r["kind"], "content": r["content"]} for r in picked]


def memory_list_all() -> list[dict]:
    return _memory_rows()


# ======================================================================
# ④ Trace（对应 pipeline/trace.py）：一个 run 一个 JSONL，begin/end 记录节点树
# ======================================================================

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def new_run_id(kind: str) -> str:
    return f"{kind}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"


class TraceRecorder:
    def __init__(self, run_id: str, traces_dir: Path, kind: str = "agent"):
        self.run_id = run_id
        self.kind = kind
        self.tokens_in = 0
        self.tokens_out = 0
        self.path = Path(traces_dir) / f"{run_id}.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file = open(self.path, "w", encoding="utf-8")
        self._seq = 0
        self._open: dict[int, float] = {}
        self._write({"type": "run_start", "run_id": run_id, "kind": kind, "ts": _now()})

    def _write(self, obj: dict) -> None:
        self._file.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self._file.flush()

    def begin(self, name: str, kind: str = "pipeline", parent: int | None = None, detail: str = "", attrs: dict | None = None) -> int:
        self._seq += 1
        self._open[self._seq] = time.monotonic()
        event = {"type": "node_begin", "node_id": self._seq, "parent": parent, "kind": kind, "name": name, "detail": detail, "ts": _now()}
        if attrs:
            event["attrs"] = attrs
        self._write(event)
        return self._seq

    def end(self, node_id: int, status: str = "ok", detail: str = "", tokens_in: int = 0, tokens_out: int = 0, attrs: dict | None = None) -> None:
        self.tokens_in += tokens_in
        self.tokens_out += tokens_out
        started = self._open.pop(node_id, None)
        ms = int((time.monotonic() - started) * 1000) if started is not None else 0
        event = {"type": "node_end", "node_id": node_id, "status": status, "detail": detail, "ms": ms, "tokens_in": tokens_in, "tokens_out": tokens_out, "ts": _now()}
        if attrs:
            event["attrs"] = attrs
        self._write(event)

    def finish(self, status: str = "ok", note: str = "") -> None:
        self._write({"type": "run_end", "status": status, "note": note, "tokens_in": self.tokens_in, "tokens_out": self.tokens_out, "ts": _now()})
        self._file.close()


def parse_trace(path: Path) -> dict:
    """把 JSONL 还原成 {"meta": ..., "nodes": [...]}（简化版，真实实现还兼容老文件与断行）。"""
    meta: dict = {}
    nodes: list[dict] = []
    index: dict[int, dict] = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        etype = event.get("type")
        if etype == "run_start":
            meta = {"run_id": event.get("run_id"), "kind": event.get("kind"), "status": "running", "note": "", "tokens_in": 0, "tokens_out": 0}
        elif etype == "node_begin":
            node = {"node_id": event["node_id"], "parent": event.get("parent"), "kind": event.get("kind", "step"), "name": event.get("name", ""), "detail": event.get("detail", ""), "status": "running", "ms": None, "tokens_in": 0, "tokens_out": 0, "attrs": dict(event.get("attrs") or {})}
            nodes.append(node)
            index[node["node_id"]] = node
        elif etype == "node_end":
            node = index.get(event.get("node_id"))
            if node is None:
                continue
            node.update(status=event.get("status", "ok"), ms=event.get("ms"), tokens_in=event.get("tokens_in", 0), tokens_out=event.get("tokens_out", 0))
            node["detail"] = event.get("detail") or node["detail"]
            node["attrs"].update(event.get("attrs") or {})
        elif etype == "run_end":
            meta.update(status=event.get("status"), note=event.get("note", ""), tokens_in=event.get("tokens_in", 0), tokens_out=event.get("tokens_out", 0))
    meta["node_count"] = len(nodes)
    return {"meta": meta, "nodes": nodes}


def render_tree(parsed: dict) -> str:
    """把节点树画成缩进文本（Trace Studio 前端做的就是这件事，只是画得更漂亮）。"""
    nodes = parsed["nodes"]
    children: dict[int | None, list[dict]] = {}
    for n in nodes:
        children.setdefault(n["parent"], []).append(n)
    lines: list[str] = []

    def walk(parent: int | None, depth: int) -> None:
        for n in children.get(parent, []):
            icon = {"ok": "✓", "failed": "✗", "skipped": "–", "cancelled": "■"}.get(n["status"], "·")
            detail = (n["detail"] or "").replace("\n", " ")[:76]
            tok = f"  [{n['tokens_in']}入/{n['tokens_out']}出]" if (n["tokens_in"] or n["tokens_out"]) else ""
            lines.append(f"{'  ' * depth}{icon} {n['name']:<26} {detail}{tok}")
            walk(n["node_id"], depth + 1)

    walk(None, 0)
    return "\n".join(lines)


# ======================================================================
# ⑤ 上下文整理（对应 agent.py 的 build_history_context / _compress_history / _tool_result_feedback）
# ======================================================================

def build_history_context(history: list[dict] | None, budget_chars: int = HISTORY_CHAR_BUDGET) -> tuple[list[dict], dict]:
    """同一会话的历史来回按字符预算整理：放得下全部原文带入；放不下把最早的折叠成摘要，较新的保留原文。"""
    turns: list[list[dict]] = []
    pending_user: str | None = None
    for item in history or []:
        if not isinstance(item, dict):
            continue
        role, content = item.get("role"), str(item.get("content") or "").strip()
        if not content:
            continue
        if role == "user":
            if pending_user is not None:  # 连续两个 user：上一个没有回答，丢弃
                pending_user = None
            pending_user = content
        elif role == "assistant" and pending_user is not None:
            turns.append([{"role": "user", "content": pending_user}, {"role": "assistant", "content": content}])
            pending_user = None
    stats = {"turns_total": len(turns), "turns_folded": 0, "turns_kept_verbatim": 0, "chars_in": sum(len(m["content"]) for t in turns for m in t), "chars_out": 0, "budget_chars": budget_chars}
    if not turns:
        return [], stats

    def size(items: list[list[dict]]) -> int:
        return sum(len(m["content"]) for t in items for m in t)

    if size(turns) <= budget_chars:
        msgs = [m for t in turns for m in t]
        stats.update(turns_kept_verbatim=len(turns), chars_out=size(turns))
        return msgs, stats

    # 超出预算：从最早的来回开始折叠。摘要最多占预算 35%，其余留给最近来回的原文。
    digest_lines: list[str] = []
    fold_n = 0
    remaining = list(turns)
    while remaining and size(remaining) > budget_chars * 0.65:
        t = remaining.pop(0)
        q, a = t[0]["content"], t[1]["content"]
        digest_lines.append(f"- 问：{q[:40]}｜答：{a[:HISTORY_KEEP_ANSWER_CHARS]}")
        fold_n += 1
    digest = {"role": "user", "content": "【历史对话摘要（较早的来回已折叠）】\n" + "\n".join(digest_lines)[: int(budget_chars * 0.35)]}
    msgs = [digest] + [m for t in remaining for m in t]
    stats.update(turns_folded=fold_n, turns_kept_verbatim=len(remaining), chars_out=sum(len(m["content"]) for m in msgs))
    return msgs, stats


def _compress_history(region: list[dict]) -> tuple[list[dict], dict]:
    """本轮工具往返过多时：把较早的折叠成一段摘要（调用行 + 结果摘要），最近 KEEP_RECENT 条保留原文。"""
    older, recent = region[:-KEEP_RECENT], region[-KEEP_RECENT:]
    lines: list[str] = []
    for m in older:
        text = m["content"].replace("\n", " ")
        if m["role"] == "assistant":
            try:
                action = (json.loads(text).get("action") or {})
                lines.append(f"- 调用 {action.get('tool', '?')}({json.dumps(action.get('arguments') or {}, ensure_ascii=False)})")
            except (ValueError, AttributeError):
                lines.append("- 模型输出")
        else:
            lines.append(f"  → 结果：{text[:120]}")
    summary = {"role": "user", "content": "【较早的工具往返摘要】\n" + "\n".join(lines)}
    new_region = [summary] + recent
    removed = sum(len(m["content"]) for m in region) - sum(len(m["content"]) for m in new_region)
    return new_region, {"folded_messages": len(older), "kept_messages": len(recent), "removed_chars": removed}


def _tool_result_feedback(name: str, result, max_chars: int = FEEDBACK_MAX_CHARS) -> str:
    """工具结果 → 给模型看的反馈。超长时先整体序列化再截断结果值，保证反馈始终是合法 JSON 且标记 truncated。"""
    payload = {"tool": name, "result": result if isinstance(result, (dict, list)) else str(result)}
    body = json.dumps(payload, ensure_ascii=False, default=str)
    if len(body) > max_chars:
        payload["result"] = json.dumps(payload["result"], ensure_ascii=False, default=str)[:max_chars] + "…（结果过长已截断）"
        payload["truncated"] = True
        payload["note"] = "结果超长已截断；这是不完整的数据，如需更多请用更小的 limit 或加过滤条件重新查询，不要把它当成全集"
        body = json.dumps(payload, ensure_ascii=False, default=str)
    return body


def _extract_json(text: str) -> dict:
    """从模型输出里稳健取出 JSON 对象：兼容 ```json 代码块、前后夹杂说明文字、字符串里含花括号。"""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("模型输出为空")
    fenced = re.search(r"```(?:json)?\s*(.*?)```", raw, re.DOTALL)
    for candidate in ([fenced.group(1).strip()] if fenced else []) + [raw]:
        try:
            value = json.loads(candidate)
            if isinstance(value, dict):
                return value
        except ValueError:
            pass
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
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        value = json.loads(raw[start : i + 1])
                        if isinstance(value, dict):
                            return value
                    except ValueError:
                        break
    raise ValueError(f"模型输出里没有合法 JSON 对象：{raw[:120]}")


def _run_with_timeout(fn, timeout_s: float, **kwargs):
    """在独立线程执行工具，超时按失败抛出（避免单个工具卡死拖垮整个会话）。"""
    box: dict = {}

    def target() -> None:
        try:
            box["ok"] = fn(**kwargs)
        except BaseException as exc:  # noqa: BLE001 - 原样抛回主线程
            box["err"] = exc

    th = threading.Thread(target=target, daemon=True, name="mini-agent-tool")
    th.start()
    th.join(timeout_s)
    if th.is_alive():
        raise TimeoutError(f"工具执行超过 {timeout_s:g}s 超时")
    if "err" in box:
        raise box["err"]
    return box.get("ok")


def _fallback_answer(tool_calls: list[dict], reason: str) -> str:
    """预算耗尽仍拿不到模型答案时，用已执行的工具调用合成诚实的兜底回答（不编造结论）。"""
    ran = "；".join(f"{tc['tool']}({json.dumps(tc['arguments'], ensure_ascii=False)})" for tc in tool_calls) or "无"
    return f"抱歉，{reason}，这次没能给出最终结论。已执行的查询：{ran}。可以在 Trace 里查看每次查询的结果。"


def build_system_prompt(loaded: list[Skill], allowed_tools: list[dict], recalled: list[dict]) -> str:
    """结构化上下文：角色与输出协议 + 可用工具 + 命中的 Skill 方法论 + 召回的长期记忆。"""
    parts = [ROLE_PROMPT, "", "## 可用工具（只能调用这些）"]
    for t in allowed_tools:
        args = "，".join(f"{k}: {v}" for k, v in t["args"].items())
        parts.append(f"- {t['name']}({args})：{t['desc']}")
    if loaded:
        parts.append("\n## 本次载入的 Skill（必须遵循其中的步骤、口径与禁止事项）")
        for sk in loaded:
            parts.append(f"\n### {sk.title}（{sk.name} v{sk.version}）\n{sk.body.strip()}")
    if recalled:
        parts.append("\n## 用户长期记忆（跨会话保留，供个性化回答参考；与工具返回的事实冲突时以工具为准）")
        parts += [f"- [{m['kind']}] {m['content']}" for m in recalled]
    return "\n".join(parts)


# ======================================================================
# ⑥ 主循环 ask()（对应 agent.py:ask）：对照阅读时按 Trace 节点名逐个找
# ======================================================================

def ask(
    question: str,
    model_fn,
    history: list[dict] | None = None,
    emit=None,
    max_rounds: int = MAX_ROUNDS,
    max_tokens_total: int = MAX_TOKENS_TOTAL,
    tool_timeout_s: float = TOOL_TIMEOUT_S,
    context_max_bytes: int = CONTEXT_MAX_BYTES,
    feedback_max_chars: int = FEEDBACK_MAX_CHARS,
    model_name: str = "scripted-model",
) -> dict:
    """跑一次 Agent 会话。model_fn(messages, max_tokens) -> (text, usage)，可注入脚本化假模型做离线测试。"""
    question = (question or "").strip()
    if not question:
        raise ValueError("问题不能为空")

    def notify(event: dict) -> None:
        if emit is not None:
            try:
                emit(event)
            except Exception:  # 推送失败不能影响主流程
                pass

    run_id = new_run_id("agent")
    recorder = TraceRecorder(run_id, STATE_DIR / "traces", "agent")
    tool_calls: list[dict] = []
    tokens_total = 0
    rounds_used = 0
    compress_count = 0
    loaded: list[Skill] = []
    recalled: list[dict] = []
    notify({"type": "start", "run_id": run_id, "question": question, "model": model_name})

    def begin(name: str, kind: str = "pipeline", parent: int | None = None, detail: str = "", attrs: dict | None = None) -> int:
        nid = recorder.begin(name, kind=kind, parent=parent, detail=detail, attrs=attrs)
        notify({"type": "node", "phase": "begin", "id": nid, "parent": parent, "name": name, "kind": kind, "status": "running", "detail": detail, "attrs": attrs or {}})
        return nid

    def end(nid: int, status: str = "ok", detail: str = "", tokens_in: int = 0, tokens_out: int = 0, attrs: dict | None = None) -> None:
        recorder.end(nid, status=status, detail=detail, tokens_in=tokens_in, tokens_out=tokens_out, attrs=attrs)
        notify({"type": "node", "phase": "end", "id": nid, "status": status, "detail": detail, "tokens_in": tokens_in, "tokens_out": tokens_out, "attrs": attrs or {}})

    try:
        # ① 意图识别（规则预处理，零 Token）
        node = begin("agent.intent", attrs={"question": question[:120]})
        intent = {"keywords": [k for k in ("多少", "记一笔", "记住", "复盘") if k in question], "history_turns": len(history or [])}
        end(node, detail=f"识别到关键词：{'、'.join(intent['keywords']) or '无'}", attrs=intent)

        # ② 召回长期记忆（只读；没有就如实记 0 条）
        node = begin("memory.recall", kind="memory", attrs={"query": question[:120]})
        recalled = memory_recall(question)
        end(node, detail=f"召回 {len(recalled)} 条长期记忆" if recalled else "暂无长期记忆，不注入", attrs={"recalled": len(recalled), "memories": recalled})

        # ③ 路由 Skill（规则打分，记录所有候选与得分，包括没选中的）
        node = begin("skill.route", kind="skill", attrs={"question": question[:120], "threshold": ROUTE_THRESHOLD, "catalog": [s.name for s in SKILLS]})
        candidates = route_skills(question)
        selected_names = [c["name"] for c in candidates if c["selected"]][:2]
        loaded = [s for s in SKILLS if s.name in selected_names]
        end(node, detail=("命中 " + "、".join(s.title for s in loaded)) if loaded else "未命中 Skill，按通用规则处理", attrs={"candidates": candidates, "selected": selected_names})

        # ④ 读取 Skill：把方法论原文载入提示词；没命中记一个 skipped 节点（图上能看出「考虑过但不需要」）
        if loaded:
            for sk in loaded:
                node = begin("skill.load", kind="skill", attrs={"skill": sk.name, "title": sk.title, "version": sk.version, "tools": list(sk.tools)})
                end(node, detail=f"「{sk.title}」方法论已载入提示词 · {len(sk.body)} 字符", attrs={"skill_chars": len(sk.body)})
        else:
            node = begin("skill.load", kind="skill", attrs={"skill": None})
            end(node, status="skipped", detail="不载入方法论")

        # ⑤ 工具集：有 Skill 时按白名单取并集收窄，否则给全部工具
        allowed_tools = _merge_tool_whitelist(loaded)
        allowed_names = [t["name"] for t in allowed_tools]
        node = begin("agent.load_tools", attrs={"tools": allowed_names, "all_tools": [t["name"] for t in TOOLS], "whitelisted": bool(loaded)})
        system_prompt = build_system_prompt(loaded, allowed_tools, recalled)
        end(node, detail=f"{len(allowed_tools)} 个工具就绪" + ("（Skill 白名单）" if loaded else ""), attrs={"prompt_chars": len(system_prompt)})

        # ⑥ 历史上下文：全部来回按字符预算整理（超出时最早的折叠为摘要，较新的保留原文）
        history_msgs, hist_stats = build_history_context(history)
        node = begin("agent.load_history", attrs=hist_stats)
        if not hist_stats["turns_total"]:
            hist_detail = "新会话，暂无历史上下文"
        elif hist_stats["turns_folded"]:
            hist_detail = f"共 {hist_stats['turns_total']} 个来回：最近 {hist_stats['turns_kept_verbatim']} 个保留原文，更早 {hist_stats['turns_folded']} 个折叠为摘要"
        else:
            hist_detail = f"全部 {hist_stats['turns_total']} 个来回原文带入"
        end(node, detail=hist_detail, attrs=hist_stats)

        messages: list[dict] = [{"role": "system", "content": system_prompt}, *history_msgs, {"role": "user", "content": f"用户提问：{question}"}]

        # ⑦ 上下文预算与执行策略快照（治理可观测）：超限直接拒绝，不截断证据
        context_bytes = len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))
        policy = {"model": model_name, "max_rounds": max_rounds, "max_tokens_total": max_tokens_total, "tool_timeout_s": tool_timeout_s, "context_max_bytes": context_max_bytes, "context_bytes": context_bytes, "feedback_max_chars": feedback_max_chars, "allowed_tools": allowed_names, "skills": [s.name for s in loaded]}
        node = begin("agent.policy", attrs=policy)
        if context_bytes > context_max_bytes:
            end(node, status="failed", detail=f"上下文 {context_bytes} 字节超过上限 {context_max_bytes}", attrs={"error": "MODEL_CONTEXT_TOO_LARGE"})
            raise ValueError(f"MODEL_CONTEXT_TOO_LARGE：本次上下文 {context_bytes} 字节超过上限 {context_max_bytes} 字节")
        end(node, detail=f"{context_bytes} 字节 / {context_max_bytes} 字节", attrs={"context_bytes": context_bytes})

        region_start = 1 + len(history_msgs) + 1  # 当前提问之后才是本轮的「思考 ↔ 工具」往返
        compress_from = region_start
        parse_fails = 0
        final_answer = ""
        forced = False

        # ============ 循环本体 ============
        while True:
            rounds_used += 1
            rounds_left = max_rounds - rounds_used + 1
            tokens_left = max_tokens_total - tokens_total
            node = begin("agent.think", kind="llm", detail=f"第 {rounds_used} 轮" + ("（预算耗尽，强制作答）" if forced else ""), attrs={"round": rounds_used, "rounds_left": rounds_left, "tokens_left": tokens_left, "forced": forced, "history_messages": len(messages)})
            notify({"type": "thinking", "round": rounds_used, "forced": forced})
            try:
                text, usage = model_fn(messages, THINK_MAX_TOKENS)
            except Exception as exc:  # 模型服务不可用：如实记录并给用户一个能理解的回答
                end(node, status="failed", detail=str(exc)[:160], attrs={"error": type(exc).__name__})
                final_answer = "抱歉，模型服务暂时不可用，这次没能完成分析。请稍后重试（本次 Trace 已记录失败原因）。"
                break
            usage = usage or {}
            tin, tout = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
            tokens_total += tin + tout
            try:
                data = _extract_json(text)
            except ValueError as exc:
                end(node, status="failed", detail=str(exc)[:160], tokens_in=tin, tokens_out=tout)
                parse_fails += 1
                if parse_fails >= 2:  # 只有解析成功才清零：连续两次失败才放弃
                    final_answer = "抱歉，模型连续两次输出都无法解析，这次分析中断。Trace 里有原始输出可排查。"
                    break
                messages.append({"role": "assistant", "content": (text or "")[:400]})
                messages.append({"role": "user", "content": "你上一条输出不是合法 JSON。请严格只输出一个 JSON 对象（thought + action 或 thought + answer）。"})
                continue
            parse_fails = 0

            thought = str(data.get("thought", ""))
            if "answer" in data:  # 模型决定作答：循环的唯一正常出口
                final_answer = str(data["answer"])
                end(node, detail="决定作答", tokens_in=tin, tokens_out=tout, attrs={"thought": thought, "answer_chars": len(final_answer)})
                notify({"type": "thought", "round": rounds_used, "decision": "answer", "thought": thought})
                break

            action = data.get("action") if isinstance(data.get("action"), dict) else {}
            tool_name = str(action.get("tool", ""))
            arguments = action.get("arguments") if isinstance(action.get("arguments"), dict) else {}
            end(node, detail=f"决定调用 {tool_name}" if tool_name else "无效 action", tokens_in=tin, tokens_out=tout, attrs={"thought": thought, "action": action})
            notify({"type": "thought", "round": rounds_used, "decision": "action", "tool": tool_name, "arguments": arguments})

            # 重复调用检测：同一工具 + 相同参数连续 3 次 → 模型在兜圈，注入提醒并进入强制作答
            def signature(name: str, args: dict) -> str:
                return json.dumps([name, args], ensure_ascii=False, sort_keys=True)

            recent = [signature(tc["tool"], tc["arguments"]) for tc in tool_calls[-2:]]
            if len(recent) == 2 and recent[0] == recent[1] and signature(tool_name, arguments) == recent[0]:
                node_rep = begin("agent.repeat_stop", attrs={"tool": tool_name, "arguments": arguments})
                end(node_rep, detail="检测到重复调用同一工具", attrs={"repeats": 3})
                messages.append({"role": "user", "content": "你已经连续多次调用同一工具且参数相同，结果不会变化。请立即基于已获取的信息给出 answer。"})
                forced = True
                continue
            if forced:  # 强制作答轮里模型仍想调工具：不再执行，用已收集数据合成兜底回答
                final_answer = _fallback_answer(tool_calls, "预算耗尽，模型在强制作答轮仍试图调用工具")
                break

            # ⑧ 工具调用：白名单校验 → 取消/超时 → 可重试错误重试一次 → 结果回传（超长截断）
            tool_node = begin(f"tool.{tool_name}" if tool_name else "tool.invalid", kind="tool", parent=node, attrs={"tool": tool_name, "arguments": arguments, "round": rounds_used})
            if tool_name not in TOOL_MAP:
                err = f"未知工具 {tool_name}，可用：{', '.join(allowed_names)}"
                end(tool_node, status="failed", detail=err[:120], attrs={"error": "unknown_tool"})
                feedback = json.dumps({"error": err}, ensure_ascii=False)
                tool_calls.append({"tool": tool_name, "arguments": arguments, "status": "failed", "round": rounds_used})
            elif tool_name not in allowed_names:
                err = f"工具 {tool_name} 不在本轮 Skill 允许的白名单内，允许：{', '.join(allowed_names)}"
                end(tool_node, status="failed", detail=err[:160], attrs={"error": "tool_not_allowed", "allowed": allowed_names})
                feedback = json.dumps({"error": err}, ensure_ascii=False)
                tool_calls.append({"tool": tool_name, "arguments": arguments, "status": "denied", "round": rounds_used})
            else:
                try:
                    fn = TOOL_MAP[tool_name]["fn"]
                    attempts = 0
                    while True:
                        attempts += 1
                        try:
                            result = _run_with_timeout(fn, tool_timeout_s, **arguments)
                            break
                        except Exception as exc:  # 限流类错误（带 retriable 属性）重试一次，其余直接抛出
                            if bool(getattr(exc, "retriable", False)) and attempts < 2:
                                time.sleep(0.05)  # 真实项目是 2s 退避
                                continue
                            raise
                    feedback = _tool_result_feedback(tool_name, result, feedback_max_chars)
                    result_chars = len(json.dumps(result, ensure_ascii=False, default=str))
                    end(tool_node, detail=json.dumps(result, ensure_ascii=False, default=str)[:120], attrs={"result_rows": len(result) if isinstance(result, list) else None, "result_chars": result_chars, "feedback_truncated": result_chars > feedback_max_chars, "attempts": attempts})
                    tool_calls.append({"tool": tool_name, "arguments": arguments, "status": "ok", "round": rounds_used})
                except TypeError as exc:  # 参数名/个数不对：把正确参数格式回传给模型让它改
                    end(tool_node, status="failed", detail=f"参数不合法：{exc}", attrs={"error": "bad_arguments"})
                    feedback = json.dumps({"error": f"参数不合法：{exc}; 正确参数：{TOOL_MAP[tool_name]['args']}"}, ensure_ascii=False)
                    tool_calls.append({"tool": tool_name, "arguments": arguments, "status": "bad_arguments", "round": rounds_used})
                except Exception as exc:
                    end(tool_node, status="failed", detail=str(exc)[:120], attrs={"error": type(exc).__name__})
                    feedback = json.dumps({"error": str(exc)[:200]}, ensure_ascii=False)
                    tool_calls.append({"tool": tool_name, "arguments": arguments, "status": "failed", "round": rounds_used})
            messages.append({"role": "assistant", "content": json.dumps({"thought": thought, "action": action}, ensure_ascii=False)})
            messages.append({"role": "user", "content": feedback})

            # ⑨ 本轮上下文压缩：超过 2 轮工具往返后，把更早的折叠成摘要，只保留最近 2 轮原文（压 TPM）
            region = messages[compress_from:]
            if len(region) >= KEEP_RECENT + 2:
                new_region, stats = _compress_history(region)
                messages[compress_from:] = new_region
                compress_from += 1
                compress_count += 1
                cnode = begin("agent.compress", attrs={"round": rounds_used, **stats})
                end(cnode, detail=f"折叠 {stats['folded_messages']} 条较早消息 → 保留最近 {stats['kept_messages'] // 2} 轮原文 · 节省 {stats['removed_chars']} 字符")

            # ⑩ 预算检查：轮次或 Token 任一到上限 → 强制作答（不再执行工具）
            if rounds_used >= max_rounds or tokens_total >= max_tokens_total:
                bnode = begin("agent.budget_stop", attrs={"max_rounds": max_rounds, "max_tokens_total": max_tokens_total, "rounds_used": rounds_used, "tokens_used": tokens_total})
                end(bnode, detail="预算耗尽，要求模型立即作答", attrs={"reason": "rounds" if rounds_used >= max_rounds else "tokens"})
                forced = True
                messages.append({"role": "user", "content": "轮次/Token 预算已用尽：请立即基于以上已获取的信息给出 answer，不要再调用工具。"})

        if not final_answer:
            final_answer = _fallback_answer(tool_calls, "预算耗尽") if forced else "抱歉，这次分析没有得出结论，请查看 Trace 排查。"

        # ⑪ 写入长期记忆：只认用户明确表达的偏好，不偷偷记录
        node = begin("memory.write", kind="memory", attrs={"rule": "仅显式表达（记住…/我以后都…）才写入"})
        extracted = memory_extract(question)
        saved = memory_save(extracted, source="agent")
        end(node, detail=(f"写入 {len(saved)} 条长期记忆" if saved else ("已存在，未重复写入" if extracted else "本轮无需写入长期记忆")), attrs={"extracted": extracted, "saved": saved})

        # ⑫ 结果交付
        node = begin("agent.answer", attrs={"rounds_used": rounds_used, "tool_calls": [tc["tool"] for tc in tool_calls], "answer_chars": len(final_answer), "tokens_used": tokens_total, "skills_loaded": [s.name for s in loaded], "compressions": compress_count})
        end(node, detail=final_answer[:60])
        note = f"「{question[:36]}」· {rounds_used} 轮 · {len(tool_calls)} 次工具调用" + (f" · Skill {len(loaded)} 个" if loaded else "") + (f" · 压缩 {compress_count} 次" if compress_count else "")
        recorder.finish("ok", note=note)
        result = {"run_id": run_id, "question": question, "answer": final_answer, "rounds": rounds_used, "tool_calls": tool_calls, "tokens_in": recorder.tokens_in, "tokens_out": recorder.tokens_out, "skills": [s.name for s in loaded], "memories_recalled": len(recalled), "memories_saved": saved, "compressions": compress_count, "history": hist_stats, "trace_path": str(recorder.path)}
        notify({"type": "answer", "text": final_answer})
        notify({"type": "done", "result": result})
        return result
    except Exception as exc:
        recorder.finish("failed", note=str(exc)[:300])
        notify({"type": "error", "message": str(exc)[:300], "run_id": run_id})
        raise


# ======================================================================
# ⑦ 演示：脚本化假模型 + 6 个场景（不需要网络与 API Key）
#     真实项目在 tests/test_agent.py 里用同样的 FakeChat 做离线单测。
# ======================================================================

class ScriptedModel:
    """按脚本依次返回模型输出，并记录收到的 messages（方便检查提示词里到底放了什么）。"""

    def __init__(self, script: list[dict], usage: tuple[int, int] = (120, 40)):
        self.script = list(script)
        self.calls: list[list[dict]] = []
        self.usage = usage

    def __call__(self, messages: list[dict], max_tokens: int):
        self.calls.append([dict(m) for m in messages])
        item = self.script.pop(0) if self.script else {"thought": "信息够了", "answer": "（脚本已耗尽：兜底作答）"}
        return json.dumps(item, ensure_ascii=False), {"prompt_tokens": self.usage[0], "completion_tokens": self.usage[1]}


def _action(tool: str, **arguments) -> dict:
    return {"thought": f"调用 {tool} 获取真实数据", "action": {"tool": tool, "arguments": arguments}}


def _show(title: str, question: str, out: dict, note: str) -> None:
    parsed = parse_trace(Path(out["trace_path"]))
    print(f"\n━━━ {title} ━━━")
    print(f"问题：{question}")
    print(f"回答：{out['answer']}")
    print(f"Trace（{Path(out['trace_path']).name} · {parsed['meta']['node_count']} 个节点 · {out['tokens_in']}入/{out['tokens_out']}出 tokens）：")
    for line in render_tree(parsed).splitlines():
        print("  " + line)
    print(f"观察：{note}")


def run_demo(state_dir: Path | None = None) -> int:
    global STATE_DIR
    STATE_DIR = Path(state_dir) if state_dir else Path(tempfile.mkdtemp(prefix="mini-agent-"))
    (STATE_DIR / "traces").mkdir(parents=True, exist_ok=True)
    reset_ledger()

    # ── 场景 1：Loop + Tool + Skill 路由 + Trace ─────────────────────────
    summary = tool_sum_by_category("2026-12")
    food = next((c for c in summary["by_category"] if c["category"] == "餐饮"), {"amount": 0, "share": 0})
    q1 = "这个月我在餐饮上花了多少？帮我做个开销复盘"
    m1 = ScriptedModel([
        _action("sum_by_category", month="2026-12"),
        {"thought": "已经有分类汇总，可以作答", "answer": f"2026 年 12 月你一共花了 {summary['total']:.0f} 元，其中餐饮 {food['amount']:.0f} 元、占 {food['share']}%，是房租之外最大的一类。建议给午餐和外卖设一个每周上限。"},
    ])
    out1 = ask(q1, m1)
    assert out1["skills"] == ["spending_review"] and out1["tool_calls"][0]["status"] == "ok"
    assert "月度开销复盘" in m1.calls[0][0]["content"] and "sum_by_category" in m1.calls[0][0]["content"]
    _show("场景 1 · Loop + Tool + Skill 路由 + Trace", q1, out1, "问题命中 spending_review → 方法论进入系统提示词、工具被收窄为白名单；模型先调工具拿数据，第二轮才作答。")

    # ── 场景 2：Skill 白名单治理（越权工具被拒绝，而不是崩溃）───────────
    reset_ledger()
    q2 = "帮我记一笔：今天午餐花了 35 元"
    m2 = ScriptedModel([
        _action("sum_by_category", month="2026-12"),  # 故意越权：record_expense 不允许汇总工具
        _action("add_transaction", date="2026-12-27", category="餐饮", amount=35, note="午餐"),
        {"thought": "写入成功，回报用户", "answer": "已记一笔：2026-12-27 餐饮 35 元（午餐）。"},
    ])
    out2 = ask(q2, m2)
    denied = [tc for tc in out2["tool_calls"] if tc["status"] == "denied"]
    assert out2["skills"] == ["record_expense"] and denied and denied[0]["tool"] == "sum_by_category"
    assert len(LEDGER) == len(_SEED_LEDGER) + 1
    feedback_seen = [m["content"] for m in m2.calls[1] if m["role"] == "user"][-1]
    assert "不在本轮 Skill 允许的白名单内" in feedback_seen
    _show("场景 2 · Skill 白名单：越权工具被拒绝", q2, out2, f"record_expense 只允许 [add_transaction, list_transactions]；模型想调 sum_by_category 被拒绝（denied），拒绝原因作为反馈回传给模型，账本最终只新增 1 笔（共 {len(LEDGER)} 笔）。")

    # ── 场景 3：长期记忆：显式写入 → 新会话召回并注入提示词 ───────────
    reset_ledger()
    q3a = "记住：我以后回答请用简洁的中文，并优先看餐饮方面的问题"
    out3a = ask(q3a, ScriptedModel([{"thought": "用户明确表达偏好，确认即可", "answer": "好的，已记住：以后用简洁中文，并优先关注餐饮。"}]))
    assert len(out3a["memories_saved"]) == 1 and not out3a["skills"]
    q3b = "这个月餐饮花了多少？"
    m3b = ScriptedModel([
        _action("sum_by_category", month="2026-12"),
        {"thought": "已有数据", "answer": f"12 月餐饮共 {food['amount']:.0f} 元，占当月总开销 {food['share']}%。"},
    ])
    out3b = ask(q3b, m3b)
    assert out3b["memories_recalled"] == 1 and "[preference]" in m3b.calls[0][0]["content"]
    assert "优先看餐饮" in m3b.calls[0][0]["content"]
    _show("场景 3 · 长期记忆：显式写入 → 新会话召回注入", q3b, out3b, f"上一问显式说「记住…」才写入（共 {len(memory_list_all())} 条）；这一问是新会话，memory.recall 召回 {out3b['memories_recalled']} 条并注入系统提示词，模型看到的用户消息里带 [preference] 标记。")

    # ── 场景 4：上下文压缩 + 预算中止 + 兜底回答 ────────────────────────
    reset_ledger()
    q4 = "统计一下这个月的开销"
    # 每轮都换一个工具/参数（避免触发重复调用检测），故意一直不给出 answer，看预算耗尽时内核怎么收场
    m4 = ScriptedModel([
        _action("list_transactions", limit=2),
        _action("search_transactions", keyword="午餐"),
        _action("sum_by_category", month="2026-11"),
        _action("sum_by_category", month="2026-12"),
        _action("list_transactions", limit=3),  # 强制作答轮里模型还想调工具 → 不再执行，走兜底回答
    ])
    out4 = ask(q4, m4, max_rounds=4, max_tokens_total=100000)
    parsed4 = parse_trace(Path(out4["trace_path"]))
    names4 = [n["name"] for n in parsed4["nodes"]]
    assert out4["compressions"] >= 1 and "agent.compress" in names4 and "agent.budget_stop" in names4
    assert out4["answer"].startswith("抱歉") and out4["rounds"] == 5
    assert any(m["content"].startswith("【较早的工具往返摘要】") for m in m4.calls[-1] if m["role"] == "user")
    _show("场景 4 · 上下文压缩 + 预算中止 + 兜底回答", q4, out4, f"模型连续调用了 4 轮不同查询、始终不给答案，耗尽 max_rounds=4 的预算：agent.compress 折叠了 {out4['compressions']} 次较早往返；agent.budget_stop 后进入强制作答轮，模型仍想调工具时内核不再执行，而是用 _fallback_answer 给出不编造数字的兜底回答（5 轮思考只执行了 4 次工具）。另注意：上一场景写入的长期记忆这次仍被召回——记忆是跨会话持久的。")

    # ── 场景 5：结构化上下文：长历史自动折叠 ──────────────────────────
    reset_ledger()
    history = [{"role": "user", "content": f"第 {i} 轮问题：" + "帮我看看上个月的餐饮明细和交通支出变化情况" * 2} for i in range(1, 13)]
    history = [m for i, q in enumerate(history, 1) for m in ({"role": "user", "content": q["content"]}, {"role": "assistant", "content": f"第 {i} 轮回答：" + "上月餐饮 320 元、交通 48 元，整体持平。" * 4})]
    m5 = ScriptedModel([{"thought": "延续上文作答", "answer": "继续看上个月：餐饮与交通与之前基本持平。"}])
    out5 = ask("继续说说餐饮的变化", m5, history=history)
    assert out5["history"]["turns_folded"] > 0 and out5["history"]["turns_kept_verbatim"] > 0
    assert any(m["content"].startswith("【历史对话摘要") for m in m5.calls[0])
    _show("场景 5 · 结构化上下文：长历史自动折叠", "继续说说餐饮的变化（附带 12 个来回历史）", out5, f"历史共 {out5['history']['turns_total']} 个来回、{out5['history']['chars_in']} 字符，超出预算 {HISTORY_CHAR_BUDGET} 字：最早的 {out5['history']['turns_folded']} 个折叠成摘要，最近 {out5['history']['turns_kept_verbatim']} 个保留原文，最终 {out5['history']['chars_out']} 字符带入。")

    # ── 场景 6：重复调用检测：模型兜圈时内核主动打断 ────────────────────
    reset_ledger()
    q6 = "这个月餐饮花了多少？"
    same = _action("sum_by_category", month="2026-12")
    m6 = ScriptedModel([same, same, same, {"thought": "信息已经足够", "answer": f"12 月餐饮共 {food['amount']:.0f} 元，占当月总开销 {food['share']}%。"}])
    out6 = ask(q6, m6)
    parsed6 = parse_trace(Path(out6["trace_path"]))
    assert "agent.repeat_stop" in [n["name"] for n in parsed6["nodes"]]
    assert len(out6["tool_calls"]) == 2 and out6["rounds"] == 4  # 第 3 次相同调用被拦截，转为强制作答
    assert out6["answer"].startswith("12 月餐饮")
    _show("场景 6 · 重复调用检测：模型兜圈时内核主动打断", q6, out6, "模型连续给出完全相同的工具调用：前两次正常执行，第 3 次被 agent.repeat_stop 拦截并注入提醒（不再浪费一次工具调用），随后进入强制作答轮，模型这轮遵守提醒直接给出 answer。")

    print(f"\n✅ 6 个场景全部通过。Trace JSONL 在：{STATE_DIR / 'traces'}")
    print("   下一步：打开 docs/AGENT-DESIGN.md，按「本文件函数 ↔ agent.py 行号」对照阅读真实实现。")
    return 0


# ======================================================================
# ⑧ 接真实模型（对应 pipeline/llm.py 的 chat()）：OpenAI 兼容 /chat/completions
# ======================================================================

def _env(name: str, default: str = "") -> str:
    import os

    return os.environ.get(f"MINI_AGENT_{name}") or os.environ.get(f"VID_INSIGHTS_LLM_{name}") or default


def openai_compatible_chat(messages: list[dict], max_tokens: int):
    """最小可用的真实模型调用：只依赖标准库 urllib。环境变量：MINI_AGENT_BASE_URL / _API_KEY / _MODEL。"""
    base_url, api_key, model = _env("BASE_URL").rstrip("/"), _env("API_KEY"), _env("MODEL")
    if not (base_url and api_key and model):
        raise RuntimeError("未配置真实模型：请设置 MINI_AGENT_BASE_URL / MINI_AGENT_API_KEY / MINI_AGENT_MODEL（或 VID_INSIGHTS_LLM_*）")
    payload = {"model": model, "messages": messages, "max_tokens": max_tokens, "temperature": 0.2}
    req = urllib.request.Request(f"{base_url}/chat/completions", data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    return body["choices"][0]["message"]["content"], body.get("usage") or {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Vid Insights · 最小 Agent 示例（个人记账领域，零第三方依赖）")
    parser.add_argument("--demo", action="store_true", help="离线演示 6 个场景（默认）")
    parser.add_argument("--live", metavar="QUESTION", help="用真实 OpenAI 兼容模型回答一个问题（需配置 MINI_AGENT_* 环境变量）")
    parser.add_argument("--state-dir", help="记忆与 Trace 的存放目录（默认用系统临时目录）")
    args = parser.parse_args(argv)

    if args.live:
        global STATE_DIR
        STATE_DIR = Path(args.state_dir) if args.state_dir else Path(tempfile.mkdtemp(prefix="mini-agent-live-"))
        (STATE_DIR / "traces").mkdir(parents=True, exist_ok=True)
        reset_ledger()
        model_name = _env("MODEL") or "openai-compatible"
        out = ask(args.live, openai_compatible_chat, model_name=model_name)
        _show("真实模型会话", args.live, out, "与演示唯一的区别是 model_fn 换成了真实模型；循环、工具、Skill、记忆、Trace 完全相同。")
        return 0

    return run_demo(Path(args.state_dir) if args.state_dir else None)


if __name__ == "__main__":
    sys.exit(main())
