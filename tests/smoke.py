#!/usr/bin/env python3
"""离线冒烟：不联网、不调用真实模型，验证「采集口径 → 报告披露 → 引用核验 → Agent 治理」主链路。

用法：python tests/smoke.py
退出码 0 表示通过；任何断言失败返回非 0。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import date
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="vid_insights-smoke-"))
os.environ["VID_INSIGHTS_DATA_DIR"] = str(TMP)
os.environ["VID_INSIGHTS_DB_URL"] = f"sqlite:///{TMP / 'smoke.db'}"

from sqlalchemy import select  # noqa: E402

from vid_insights import db as db_mod  # noqa: E402
from vid_insights.models import AnalysisReport, Comment, IngestCoverage, Work, WorkMetricsSnapshot  # noqa: E402
from vid_insights.pipeline.agent import ask  # noqa: E402
from vid_insights.pipeline.report import generate_report  # noqa: E402
from vid_insights.pipeline.trace import parse_trace  # noqa: E402
from vid_insights.settings import get_settings  # noqa: E402


def check(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)
    print(f"  ✓ {msg}")


def main() -> int:
    get_settings.cache_clear()
    db_mod.engine = None
    db_mod.init_db()

    print("[1] 造数据：1 个作品 + 12 条评论 + 指标快照 + 采集覆盖率")
    with db_mod.session_scope() as s:
        w = Work(platform="bilibili", work_id="BVSMOKE", title="冒烟视频", author_name="UP", duration_s=120)
        s.add(w)
        s.flush()
        for i in range(12):
            s.add(Comment(platform="bilibili", comment_id=f"s{i}", work_fk=w.id, author_name=f"u{i}",
                          content=f"第{i}条评论，内容不错" if i % 2 else f"第{i}条，节奏拖沓",
                          like_count=50 - i, reply_count=0))
        s.add(WorkMetricsSnapshot(work_fk=w.id, snap_date=date(2026, 1, 1), play=10000, like=500,
                                  coin=100, favorite=200, share=10, reply=60, danmaku_count=40))
        s.add(IngestCoverage(work_fk=w.id, run_id="ingest-smoke", requested=1000, fetched=12, top_level=12,
                             replies=0, server_total=60, coverage="target_reached", coverage_ratio=20.0,
                             capped=False, auth="login", note=""))
        s.flush()
        pk = w.id

    print("[2] 生成规则版报告（不调用模型）")
    rep = generate_report(pk, use_llm=False)
    cov = rep["stats"]["data_coverage"]
    check(cov["server_total"] == 60, "报告披露全站评论数")
    check(cov["fetched_total"] == 12 and cov["coverage_ratio"] == 20.0, "报告披露覆盖率")
    check("数据来源与口径" in rep["markdown"], "Markdown 含「数据来源与口径」")
    check("局限与说明" in rep["markdown"], "Markdown 含「局限与说明」")
    html_text = Path(rep["html_path"]).read_text(encoding="utf-8")
    check("讨论面分布" in html_text, "HTML 含讨论面分布")
    with db_mod.session_scope() as s:
        row = s.execute(select(AnalysisReport).where(AnalysisReport.work_fk == pk)).scalar_one()
        check(row.comments_at_generation == 12, "报告记录生成时评论数（供过期判断）")
        check(row.coverage.get("server_total") == 60, "报告保存覆盖率口径")
        check(row.quality.get("citations_total", 0) >= 1, "报告保存引用核验质量指标")

    print("[3] Agent 治理：策略节点 + 上下文预算")
    def fake_chat(messages, max_tokens):
        return json.dumps({"thought": "直接答", "answer": "好的"}), {"prompt_tokens": 10, "completion_tokens": 5}

    out = ask("你好", chat_fn=fake_chat)
    trace = parse_trace(get_settings().data_dir / "traces" / f"{out['run_id']}.jsonl")
    policy = [n for n in trace["nodes"] if n["name"] == "agent.policy"]
    check(bool(policy), "Trace 含 agent.policy 治理节点")
    a = policy[0]["attrs"]
    check(a["context_bytes"] > 0 and a["max_rounds"] >= 1, "策略节点记录上下文字节与轮次上限")

    print("\n✅ 离线冒烟通过（无网络、无真实模型调用）")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"\n❌ 冒烟失败：{exc}")
        sys.exit(1)
