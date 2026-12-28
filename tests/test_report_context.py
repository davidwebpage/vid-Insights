"""报告增强：视频侧上下文（简介/标签/章节/摘要）与传播表现（指标快照）进入 MD / HTML。"""

from __future__ import annotations

import datetime as dt

import pytest

from vid_insights import db as db_mod
from vid_insights.pipeline.report import _build_performance, _build_video_context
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


def _seed_work():
    from vid_insights.models import Comment, Danmaku, IngestCoverage, Work, WorkMetricsSnapshot

    extra = {
        "profile": {
            "author": {"follower": 12345, "official_title": "百大UP主"},
            "tags": [{"name": "景德镇"}, {"name": "旅行"}],
            "player": {"view_points": [
                {"from_s": 0, "to_s": 100, "content": "开场"},
                {"from_s": 100, "to_s": 300, "content": "正片"},
            ]},
        },
        "summary": {"ok": True, "text": "测试字幕摘要", "points": ["要点一"], "subtitle_lines": 42},
    }
    with db_mod.session_scope() as s:
        w = Work(platform="bilibili", work_id="BVCTX", title="景德镇测试", author_name="UP主",
                 author_id="1", duration_s=300, desc="这是一条关于景德镇的简介", extra=extra)
        s.add(w)
        s.flush()
        for i in range(3):
            s.add(Comment(platform="bilibili", comment_id=f"c{i}", work_fk=w.id,
                          author_name=f"u{i}", content=f"第{i}条评论", like_count=10 - i))
        for i, offset in enumerate((50_000, 150_000, 200_000, 250_000)):
            s.add(Danmaku(work_fk=w.id, offset_ms=offset, content=f"弹幕{i}"))
        s.add(WorkMetricsSnapshot(work_fk=w.id, snap_date=dt.date(2026, 1, 1),
                                  snap_time=dt.datetime(2026, 1, 1, 8, 0),
                                  play=1000, like=100, coin=50, favorite=80, share=20,
                                  danmaku_count=10, reply=10))
        s.add(WorkMetricsSnapshot(work_fk=w.id, snap_date=dt.date(2026, 1, 2),
                                  snap_time=dt.datetime(2026, 1, 2, 8, 0),
                                  play=2000, like=200, coin=100, favorite=160, share=40,
                                  danmaku_count=20, reply=20))
        s.add(IngestCoverage(work_fk=w.id, run_id="ingest-ctx", requested=100, fetched=3,
                             top_level=3, replies=0, server_total=3, coverage="complete",
                             coverage_ratio=100.0, capped=False, auth="login", note=""))
        s.flush()
        return w.id


def test_report_includes_video_context_and_performance(temp_db):
    from vid_insights.pipeline.report import generate_report

    pk = _seed_work()
    out = generate_report(pk, use_llm=False)
    stats = out["stats"]
    vc = stats["video_context"]
    assert vc["description"] == "这是一条关于景德镇的简介"
    assert vc["tags"] == ["景德镇", "旅行"]
    assert [c["content"] for c in vc["chapters"]] == ["开场", "正片"]
    # 章节弹幕：开场 1 条（50s），正片 3 条
    assert [c["danmaku_count"] for c in vc["chapters"]] == [1, 3]
    assert vc["chapters"][1]["is_peak"] is True
    assert vc["content_summary"]["text"] == "测试字幕摘要"
    assert vc["peak_moment"]["content"] == "开场"

    perf = stats["performance"]
    assert perf["metrics"]["play"] == 2000
    assert perf["rates"]["engagement"] == 25.0  # (200+100+160+40)/2000
    assert perf["growth"]["delta"]["play"] == 1000
    assert perf["growth"]["pct"]["play"] == 100.0
    assert perf["snapshots"] == 2

    md = out["markdown"]
    assert "视频内容概览（内容侧）" in md
    assert "章节 × 弹幕热度" in md
    assert "传播表现（数据侧）" in md
    assert "测试字幕摘要" in md
    assert "较上一快照" not in md
    assert "未取得可用字幕或平台 AI 总结" not in md
    assert "指标快照：" not in md
    html = open(out["html_path"], encoding="utf-8").read()
    assert "<h2>视频内容概览（内容侧）</h2>" in html
    assert "<h2>传播表现（数据侧）</h2>" in html
    assert "测试字幕摘要" in html
    assert "未取得可用字幕或平台 AI 总结" not in html
    assert "指标快照：" not in html
    assert "较上一快照" not in html
    assert "perf-cards" in html and "perf-rates" in html
    assert html.count("<details") == 1  # 所有主题的引用合在一个大折叠里


def test_context_helpers_degrade_without_extra_data():
    # 没有 extra / 没有快照：不报错，返回空结构
    assert _build_video_context({"title": "t", "duration_s": 10}, [], None)["chapters"] == []
    assert _build_performance([]) == {}
    out = _build_performance([{"snap_time": "", "play": 12, "like": 1}])
    assert out["metrics"]["play"] == 12
    assert out["growth"] is None
    assert out["rates"]["engagement"] == round(1 / 12 * 100, 2)


def test_video_context_block_is_injected_into_llm_prompt():
    from vid_insights.pipeline.llm import _video_context_block

    block = _video_context_block({
        "desc": "一个关于景德镇的旅行视频",
        "tags": ["景德镇", "旅行"],
        "chapters": [{"content": "开场"}, {"content": "正片"}],
        "content_summary": {"text": "字幕摘要内容"},
    })
    assert "景德镇" in block and "开场 → 正片" in block and "字幕摘要内容" in block
    assert "禁止当作观点引用" in block
    assert _video_context_block({"title": "无简介"}) == ""


def test_only_latest_report_is_kept(temp_db):
    from sqlalchemy import select

    from vid_insights.models import AnalysisReport
    from vid_insights.pipeline.report import generate_report

    pk = _seed_work()
    first = generate_report(pk, use_llm=False)
    first_files = [first["md_path"], first["html_path"]]
    second = generate_report(pk, use_llm=False)
    with db_mod.session_scope() as s:
        rows = s.execute(select(AnalysisReport).where(AnalysisReport.work_fk == pk)).scalars().all()
    assert [r.run_id for r in rows] == [second["run_id"]]
    assert all(not __import__("pathlib").Path(p).exists() for p in first_files)
    assert __import__("pathlib").Path(second["md_path"]).exists()


def test_report_layout_overall_inside_video_overview_and_grouped_pills(temp_db):
    """总体结论并入视频内容概览模块；折叠内按主题分组并带情绪标签；主题卡片不再带情绪 pill。"""
    from vid_insights.pipeline.report import generate_report

    pk = _seed_work()
    out = generate_report(pk, use_llm=False)
    assert out["stats"].get("overall") == ""  # 规则版不产生总体结论
    # 带总体结论时：正文只在「视频内容概览（内容侧）」模块内，位于主题反馈之前
    # （「局限与说明」的固定文案「主题与总体结论」不含「总体结论（」这个标题形态）
    out2 = generate_report(pk, use_llm=False)
    md = out2["markdown"]
    assert md.count("总体结论（") == 0
    from vid_insights.pipeline.report import _render_markdown
    md2 = _render_markdown(out2["work"], {**out2["stats"], "overall": "这是一段总体结论"}, out2["themes"], "这是一段总体结论", out2["run_id"])
    assert md2.count("总体结论（") == 1
    assert md2.index("视频内容概览（内容侧）") < md2.index("总体结论（") < md2.index("主题反馈")
    html = open(out2["html_path"], encoding="utf-8").read()
    # 折叠里的分组标题带情绪标签（种子数据只有 1 个主题组）
    group = html[html.index('<details class="theme-refs">'):html.index("<h2>高赞评论 TOP5</h2>")]
    assert group.count('<span class="pill ') == group.count('<div class="theme-ref-head">') == 1
    # 主题卡片不再带情绪 pill
    theme_area = html[html.index("<h2>主题分布</h2>"):html.index('<details class="theme-refs">')]
    assert '<span class="pill' not in theme_area


def test_deep_insights_migrated_into_report(temp_db):
    """深度洞察（文本与讨论）随报告落库与渲染；面板的「深度洞察」页签已移除。"""
    from vid_insights.pipeline.report import generate_report

    pk = _seed_work()
    out = generate_report(pk, use_llm=False)
    di = out["stats"]["deep_insights"]
    assert di["text"]["top_words"], "高频词应基于评论+弹幕计算"
    assert "讨论深度" in out["markdown"] and "高频词" in out["markdown"]
    assert "深度洞察（文本与讨论）" in out["markdown"]
    assert di["discussion"]["avg_replies"] == 0.0  # 种子评论无回复
    html = open(out["html_path"], encoding="utf-8").read()
    assert "<h2>深度洞察（文本与讨论）</h2>" in html
    # 分析面板不再有「深度洞察」页签与容器
    index_html = open("src/vid_insights/web/index.html", encoding="utf-8").read()
    assert 'data-tab="insights"' not in index_html
    assert 'id="sub-insights"' not in index_html
    # 评论/弹幕表格使用滚动子容器
    assert 'table-scroll' in index_html
