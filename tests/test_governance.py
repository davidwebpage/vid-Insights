"""报告口径 / 数据覆盖率 / 历史报告过期 / 引用核验 / Agent 治理 单测。"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from vid_insights import db as db_mod
from vid_insights.pipeline.report import _build_data_coverage, _verify_citations
from vid_insights.settings import get_settings


@pytest.fixture()
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("VID_INSIGHTS_DB_URL", f"sqlite:///{tmp_path / 't.db'}")
    get_settings.cache_clear()
    db_mod.engine = None
    db_mod.SessionLocal = None
    db_mod.init_db()
    yield tmp_path
    db_mod.engine = None
    db_mod.SessionLocal = None
    get_settings.cache_clear()


def _seed(work_id="BV1", n_comments=10):
    from vid_insights.models import Comment, IngestCoverage, Work, WorkMetricsSnapshot

    with db_mod.session_scope() as s:
        w = Work(platform="bilibili", work_id=work_id, title="测试视频", author_name="UP", duration_s=100)
        s.add(w)
        s.flush()
        for i in range(n_comments):
            s.add(Comment(platform="bilibili", comment_id=f"c{i}", work_fk=w.id,
                          author_name=f"u{i}", content=f"这是第{i}条评论，内容不错" if i % 2 else f"第{i}条，节奏有点拖",
                          like_count=100 - i, reply_count=0))
        s.add(WorkMetricsSnapshot(work_fk=w.id, snap_date=__import__("datetime").date(2026, 1, 1),
                                  play=10000, like=500, coin=100, favorite=200, share=10, reply=100, danmaku_count=50))
        s.add(IngestCoverage(work_fk=w.id, run_id="ingest-x", requested=1000, fetched=n_comments,
                             top_level=n_comments, replies=0, server_total=100, coverage="target_reached",
                             coverage_ratio=float(n_comments), capped=False, auth="login", note=""))
        s.flush()
        return w.id


def test_report_discloses_coverage_and_persists_columns(temp_db):
    from vid_insights.models import AnalysisReport
    from vid_insights.pipeline.report import generate_report

    pk = _seed(n_comments=10)
    out = generate_report(pk, use_llm=False)
    cov = out["stats"]["data_coverage"]
    assert cov["server_total"] == 100
    assert cov["fetched_total"] == 10
    assert cov["coverage_ratio"] == 10.0
    assert cov["auth"] == "login"
    assert "数据来源与口径" in out["markdown"]
    assert "局限与说明" in out["markdown"]
    with db_mod.session_scope() as s:
        rep = s.execute(select(AnalysisReport).where(AnalysisReport.work_fk == pk)).scalar_one()
        assert rep.comments_at_generation == 10
        assert rep.coverage["server_total"] == 100
        assert rep.quality["citations_total"] >= 1


def test_build_data_coverage_flags_anonymous_and_low_ratio():
    comments = [{"comment_id": "1", "parent_comment_id": None}, {"comment_id": "2", "parent_comment_id": "1"}]
    cov = _build_data_coverage(comments, [], {"reply": 1000}, {"server_total": 1000, "auth": "anonymous", "capped": True})
    assert cov["fetched_total"] == 2 and cov["replies"] == 1
    assert cov["level"] == "insufficient"
    assert any("匿名" in w for w in cov["warnings"])


def test_report_brief_marks_stale_when_data_grew():
    from vid_insights.api.main import _report_brief

    rep = SimpleNamespace(run_id="r1", work_fk=1, created_at=None, use_llm=False,
                          themes=[1, 2], stats={"neg_ratio": 3.0, "raw_count": 41},
                          comments_at_generation=41, coverage={"server_total": 1000, "coverage_ratio": 4.1,
                                                               "level_label": "严重不足", "auth": "anonymous"})
    old = _report_brief(rep, current_comments=810, is_latest=False)
    assert old["is_stale"] is True and old["comments_at_generation"] == 41
    fresh = _report_brief(rep, current_comments=41, is_latest=True)
    assert fresh["is_stale"] is False and fresh["is_latest"] is True


def test_verify_citations_drops_fabricated_and_recovers_by_content():
    valid = {"c1": "这条讲得很好", "c2": "节奏太慢了"}
    themes = [
        {"title": "T", "summary": "s", "comments": [
            {"comment_id": "c1", "content": "这条讲得很好"},
            {"comment_id": "fake", "content": "节奏太慢了"},       # id 假、正文真实 → 兜底匹配
            {"comment_id": "nope", "content": "完全不存在的评论"},  # 无法回溯 → 剔除
        ]},
    ]
    kept, dropped, verified = _verify_citations(themes, valid)
    assert dropped == 1 and verified == 2
    assert len(kept[0]["comments"]) == 2
    assert kept[0]["comments"][1]["comment_id"] == "c2"


def test_tool_timeout_raises():
    from vid_insights.pipeline.agent import _run_with_timeout

    def slow(**kwargs):
        time.sleep(0.5)
        return "ok"

    with pytest.raises(TimeoutError):
        _run_with_timeout(slow, 0.1)


def test_agent_policy_node_records_governance(temp_db, monkeypatch):
    from vid_insights.pipeline.agent import ask
    from vid_insights.pipeline.trace import parse_trace

    def fake_chat(messages, max_tokens):
        return json.dumps({"thought": "直接答", "answer": "好的"}), {"prompt_tokens": 10, "completion_tokens": 5}

    out = ask("你好", chat_fn=fake_chat)
    path = get_settings().data_dir / "traces" / f"{out['run_id']}.jsonl"
    trace = parse_trace(path)
    policy = [n for n in trace["nodes"] if n["name"] == "agent.policy"]
    assert policy, "必须有 agent.policy 治理节点"
    a = policy[0]["attrs"]
    assert a["max_rounds"] >= 1 and a["max_tokens_total"] > 0
    assert a["context_bytes"] > 0 and a["context_max_bytes"] > 0
    assert isinstance(a["allowed_tools"], list)


def test_agent_context_too_large_is_rejected(temp_db, monkeypatch):
    from vid_insights.pipeline.agent import ask

    monkeypatch.setenv("VID_INSIGHTS_AGENT_CONTEXT_MAX_BYTES", "200")
    get_settings.cache_clear()

    def fake_chat(messages, max_tokens):
        return json.dumps({"answer": "x"}), {}

    with pytest.raises(ValueError, match="MODEL_CONTEXT_TOO_LARGE"):
        ask("请分析这个视频的全部评论和弹幕并给出详细报告" * 20, chat_fn=fake_chat)


# ======================================================================
# LLM 全量分批主题归纳 + 平台计数 vs 接口可枚举 差额披露
# ======================================================================


def _fake_settings():
    from vid_insights.settings import Settings

    return Settings(db_url="sqlite://", data_dir=__import__("pathlib").Path("/tmp"), bili_rate_seconds=1.0,
                    llm_base_url="https://x/v1", llm_api_key="k", llm_model="Qwen/Qwen3.5-4B", cors_origins=["*"])


def test_llm_themes_cover_all_comments_in_batches(monkeypatch):
    """300 条评论（>120/批）：必须分多批全部送入模型，并按标题合并主题、累计计数。"""
    from vid_insights.pipeline import llm

    comments = [
        {"comment_id": f"c{i}", "author_name": f"u{i}",
         "content": ("讲得很清楚内容有用，节奏也好" if i % 2 else "太长了节奏拖，画面不错但信息量少") + f" 第{i}条",
         "like_count": 300 - i, "weight": 1, "sentiment": 1 if i % 2 else -1}
        for i in range(300)
    ]
    seen = []

    def fake_chat(settings, messages, max_tokens=2000, model=None):
        user = messages[1]["content"]
        seen.append(user)
        import re as _re

        ids = _re.findall(r'"id": "(c\d+)"', user)
        cat = []
        m = _re.search(r'【已有主题目录】[^\n]*\n(\[.*?\])\n', user)
        if m:
            cat = json.loads(m.group(1))
        pos = [i for i in ids if comments[int(i[1:])]["sentiment"] == 1]
        neg = [i for i in ids if comments[int(i[1:])]["sentiment"] == -1]
        themes = []

        def mk(group, title):
            hit = next((c for c in cat if c["title"] == title), None)
            return {"id": hit["id"] if hit else None, "title": title,
                    "sentiment": "正面" if title == "干货好评" else "负面",
                    "summary": "摘要", "comment_ids": group[:5], "count": len(group)}

        if pos:
            themes.append(mk(pos, "干货好评"))
        if neg:
            themes.append(mk(neg, "节奏吐槽"))
        return json.dumps({"themes": themes, "overall": "总体结论"}, ensure_ascii=False), {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}

    monkeypatch.setattr(llm, "chat", fake_chat)
    work = {"title": "测试", "author_name": "UP", "duration_s": 100}
    themes, overall, usage = llm.themes_from_llm(_fake_settings(), work, comments)

    assert len(seen) == 3, "300 条按 120/批 → 3 批"
    assert usage["batches"] == 3 and usage["total"] == 300 and usage["assigned"] == 300
    assert usage["failed_batches"] == 0
    # 全部 300 条都进入了提示词
    sent_ids = set()
    import re as _re

    for u in seen:
        sent_ids.update(_re.findall(r'"id": "(c\d+)"', u))
    assert len(sent_ids) == 300
    by_title = {t["title"]: t for t in themes}
    assert by_title["干货好评"]["count"] == 150 and by_title["节奏吐槽"]["count"] == 150
    assert len(by_title["干货好评"]["comments"]) <= 10
    assert overall.count("总体结论") == 1, "多批返回的同一段总体结论要去重"


def test_llm_themes_small_input_single_call(monkeypatch):
    from vid_insights.pipeline import llm

    comments = [{"comment_id": "a1", "author_name": "u", "content": "真好", "like_count": 1, "weight": 1, "sentiment": 1}]
    calls = []

    def fake_chat(settings, messages, max_tokens=2000, model=None):
        calls.append(messages[1]["content"])
        return json.dumps({"themes": [{"title": "好评", "sentiment": "正面", "summary": "s", "comment_ids": ["a1"], "count": 1}], "overall": "ok"}, ensure_ascii=False), {"prompt_tokens": 1, "completion_tokens": 1}

    monkeypatch.setattr(llm, "chat", fake_chat)
    themes, overall, usage = llm.themes_from_llm(_fake_settings(), {"title": "t", "author_name": "u", "duration_s": 1}, comments)
    assert len(calls) == 1 and usage["batches"] == 1 and usage["assigned"] == 1
    assert "全部" in calls[0] or "以上全部评论" in calls[0]
    assert themes[0]["title"] == "好评" and overall == "ok"


def test_coverage_discloses_gap_between_platform_count_and_enumerable():
    from vid_insights.pipeline.report import _build_data_coverage

    comments = [{"comment_id": "1", "parent_comment_id": None}, {"comment_id": "2", "parent_comment_id": "1"}]
    # 平台计数 89，接口可枚举 2 条（其余被折叠/仅 App 可见），登录态未 capped
    many = [{"comment_id": str(i), "parent_comment_id": None} for i in range(40)]
    cov = _build_data_coverage(many, [], {"reply": 89}, {"server_total": 89, "auth": "login", "capped": False, "stop_reason": "empty_page", "coverage_ratio": 44.9})
    assert cov["platform_total"] == 89 and cov["enumerable"] == 40 and cov["unreachable"] == 49
    assert cov["level"] == "complete", "翻到空页且未 capped → 已取全可枚举评论，不应被判定为严重不足"
    assert any("差额 49 条" in w and "不代表漏采" in w for w in cov["warnings"])
    # 完全枚举时无警告
    full = _build_data_coverage(comments, [], {"reply": 2}, {"server_total": 2, "auth": "login", "capped": False})
    assert full["unreachable"] == 0 and full["level"] == "complete" and not full["warnings"]
    # 匿名被截断仍是严重不足
    anon = _build_data_coverage(comments, [], {"reply": 1000}, {"server_total": 1000, "auth": "anonymous", "capped": True})
    assert anon["level"] == "insufficient"


# ======================================================================
# 工具超时的副作用治理：合作式取消 + 超时后不再重复副作用工具
# ======================================================================


def test_tool_timeout_sets_timeout_event():
    import threading

    from vid_insights.pipeline.agent import _run_with_timeout

    ev = threading.Event()

    def slow(**kwargs):
        time.sleep(0.5)
        return "ok"

    with pytest.raises(TimeoutError):
        _run_with_timeout(slow, 0.05, timeout_event=ev)
    assert ev.is_set()


def test_generate_report_cancel_event_stops_before_writing(temp_db):
    import threading

    from vid_insights.models import AnalysisReport
    from vid_insights.pipeline.report import generate_report

    pk = _seed(n_comments=5)
    ev = threading.Event()
    ev.set()
    with pytest.raises(RuntimeError, match="取消"):
        generate_report(pk, use_llm=False, cancel_event=ev)

    reports_dir = temp_db / "reports"
    assert not reports_dir.exists() or not list(reports_dir.glob("*"))
    with db_mod.session_scope() as s:
        assert s.execute(select(AnalysisReport)).scalars().all() == []


def test_ask_timeout_cancels_side_effect_tool_and_blocks_retry(temp_db, monkeypatch):
    """工具超时后：超时信号置位让 generate_report 收尾退出；同一轮不再重复执行这个副作用工具。"""
    from vid_insights.pipeline import agent as agent_mod

    pk = _seed(n_comments=5)
    monkeypatch.setenv("VID_INSIGHTS_AGENT_TOOL_TIMEOUT", "0.05")
    get_settings.cache_clear()

    state = {"cancelled": False}

    def slow_gen(work_pk, use_llm=False, model=None, cancel_event=None):
        if cancel_event is not None:
            cancel_event.wait(2.0)
            state["cancelled"] = cancel_event.is_set()
        raise RuntimeError("报告生成已取消（工具调用超时）")

    monkeypatch.setitem(agent_mod.TOOL_MAP["generate_report"], "fn", slow_gen)

    replies = [
        {"thought": "生成报告", "action": {"tool": "generate_report", "arguments": {"work_pk": pk}}},
        {"thought": "再试一次", "action": {"tool": "generate_report", "arguments": {"work_pk": pk}}},
        {"thought": "如实说明", "answer": "报告生成超时了，请稍后再试。"},
    ]
    n_calls = {"n": 0}

    def fake_chat(messages, max_tokens):
        i = n_calls["n"]
        n_calls["n"] += 1
        return json.dumps(replies[min(i, len(replies) - 1)], ensure_ascii=False), {"prompt_tokens": 10, "completion_tokens": 5}

    out = agent_mod.ask("帮我生成一份分析报告", chat_fn=fake_chat)

    assert state["cancelled"] is True, "超时信号应置位，让支持取消的工具退出"
    assert [tc["status"] for tc in out["tool_calls"]] == ["failed", "blocked"]
    assert out["answer"] == "报告生成超时了，请稍后再试。"
    assert n_calls["n"] == 3
