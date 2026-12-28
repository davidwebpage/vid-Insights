"""Trace 可观测：每次采集/分析执行都落一份 JSONL（节点树 + 耗时 + Token），数据库存索引。

借鉴 EchoFrame 的 Trace Studio 思路，极简化：一个 run 一个 JSONL 文件，
begin/end 记录节点父子关系与耗时，前端按 node_id/parent 还原执行树。

节点除基础字段外可带 attrs（任意 JSON），前端「节点详情」面板直接展示，
所以采集/分析流水线把关键上下文（模型、条数、端点…）都记在这里。
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ..db import session_scope
from ..models import AgentRun


def new_run_id(kind: str) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return f"{kind}-{stamp}-{uuid.uuid4().hex[:6]}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _ts_ms(value: str | None) -> float | None:
    """ISO 时间戳 → 毫秒（UTC）。解析不了就返回 None，前端据此降级。"""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp() * 1000
    except ValueError:
        return None


class TraceRecorder:
    def __init__(self, run_id: str, data_dir: Path, kind: str):
        self.run_id = run_id
        self.kind = kind
        self.tokens_in = 0
        self.tokens_out = 0
        self.path = Path(data_dir) / "traces" / f"{run_id}.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file = open(self.path, "w", encoding="utf-8")
        self._seq = 0
        self._open_nodes: dict[int, float] = {}
        self._write({"type": "run_start", "run_id": run_id, "kind": kind, "ts": _now()})

    def _write(self, obj: dict) -> None:
        self._file.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self._file.flush()

    def begin(
        self,
        name: str,
        kind: str = "step",
        parent: int | None = None,
        detail: str = "",
        attrs: dict | None = None,
    ) -> int:
        self._seq += 1
        self._open_nodes[self._seq] = time.monotonic()
        event = {
            "type": "node_begin",
            "node_id": self._seq,
            "parent": parent,
            "kind": kind,
            "name": name,
            "detail": detail,
            "ts": _now(),
        }
        if attrs:
            event["attrs"] = attrs
        self._write(event)
        return self._seq

    def end(
        self,
        node_id: int,
        status: str = "ok",
        detail: str = "",
        tokens_in: int = 0,
        tokens_out: int = 0,
        attrs: dict | None = None,
    ) -> None:
        self.tokens_in += tokens_in
        self.tokens_out += tokens_out
        started = self._open_nodes.pop(node_id, None)
        ms = int((time.monotonic() - started) * 1000) if started is not None else 0
        event = {
            "type": "node_end",
            "node_id": node_id,
            "status": status,
            "detail": detail,
            "ms": ms,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "ts": _now(),
        }
        if attrs:
            event["attrs"] = attrs
        self._write(event)

    def finish(self, status: str = "ok", note: str = "") -> None:
        self._write(
            {
                "type": "run_end",
                "status": status,
                "note": note,
                "tokens_in": self.tokens_in,
                "tokens_out": self.tokens_out,
                "ts": _now(),
            }
        )
        self._file.close()


def parse_trace(path: Path) -> dict:
    """把 JSONL 还原成 {"meta": 运行信息, "nodes": 节点列表}。

    节点字段：node_id / parent / kind / name / detail / status / ms /
    tokens_in / tokens_out / started_at / ended_at / attrs。
    老文件（没有 attrs、没有结束时间）同样可解析，缺的字段为 None / 空。
    """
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
            meta = {
                "run_id": event.get("run_id"),
                "kind": event.get("kind"),
                "started_at": event.get("ts"),
                "ended_at": None,
                "status": "running",
                "note": "",
                "tokens_in": 0,
                "tokens_out": 0,
            }
        elif etype == "node_begin":
            node = {
                "node_id": event.get("node_id"),
                "parent": event.get("parent"),
                "kind": event.get("kind", "step"),
                "name": event.get("name", ""),
                "detail": event.get("detail", ""),
                "status": "running",
                "ms": None,
                "tokens_in": 0,
                "tokens_out": 0,
                "started_at": event.get("ts"),
                "ended_at": None,
                "attrs": dict(event.get("attrs") or {}),
            }
            nodes.append(node)
            index[node["node_id"]] = node
        elif etype == "node_end":
            node = index.get(event.get("node_id"))
            if node is None:
                continue
            node["status"] = event.get("status", "ok")
            node["ms"] = event.get("ms")
            # 结束事件里的 detail 是「结果」（如 决定调用 get_insights / 已取消…），比 begin 时的占位描述更有信息量；为空才保留 begin 的
            node["detail"] = event.get("detail") or node["detail"]
            node["tokens_in"] = event.get("tokens_in", 0)
            node["tokens_out"] = event.get("tokens_out", 0)
            node["ended_at"] = event.get("ts")
            node["attrs"].update(event.get("attrs") or {})
        elif etype == "run_end":
            meta["status"] = event.get("status")
            meta["note"] = event.get("note", "")
            meta["tokens_in"] = event.get("tokens_in", 0)
            meta["tokens_out"] = event.get("tokens_out", 0)
            meta["ended_at"] = event.get("ts")

    # 派生字段：节点没有 ms 时用起止时间补；运行耗时优先用 run 起止时间
    starts = [t for t in (_ts_ms(n["started_at"]) for n in nodes) if t is not None]
    ends = [t for t in (_ts_ms(n["ended_at"]) for n in nodes) if t is not None]
    for node in nodes:
        if node["ms"] is None:
            s, e = _ts_ms(node["started_at"]), _ts_ms(node["ended_at"])
            if s is not None and e is not None:
                node["ms"] = max(0, int(e - s))
    duration = None
    run_start, run_end = _ts_ms(meta.get("started_at")), _ts_ms(meta.get("ended_at"))
    if run_start is not None and run_end is not None:
        duration = max(0, int(run_end - run_start))
    elif starts and ends:
        duration = max(0, int(max(ends) - min(starts)))
    else:
        top = [n["ms"] or 0 for n in nodes if n["parent"] is None]
        duration = sum(top) or None
    meta["duration_ms"] = duration
    meta["node_count"] = len(nodes)
    return {"meta": meta, "nodes": nodes}


def start_run(run_id: str, kind: str) -> None:
    with session_scope() as session:
        session.add(AgentRun(run_id=run_id, kind=kind, status="running"))


def finish_run(run_id: str, status: str, tokens_in: int = 0, tokens_out: int = 0, note: str = "") -> None:
    with session_scope() as session:
        run = session.query(AgentRun).filter(AgentRun.run_id == run_id).one_or_none()
        if run:
            run.status = status
            run.finished_at = datetime.now(timezone.utc)
            run.tokens_in = tokens_in
            run.tokens_out = tokens_out
            run.note = note[:500]
