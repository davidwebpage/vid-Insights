"""报告图表（纯内联 SVG/HTML）单测：空数据不报错、关键图形元素存在、数字正确。"""

from __future__ import annotations

from vid_insights.pipeline import charts


def test_sentiment_donut_renders_segments_and_total():
    svg = charts.sentiment_donut(156, 632, 22)
    assert svg.count("<circle") == 4  # 底环 + 3 段
    assert ">810<" in svg and "条评论" in svg
    assert "正面 156 条（19.3%）" in svg
    assert charts.sentiment_donut(0, 0, 0) == ""


def test_coverage_bar_shows_enum_and_gap():
    html = charts.coverage_bar({"platform_total": 89, "enumerable": 49, "unreachable": 40, "coverage_ratio": 55.1})
    assert "ch-cov-seg" in html or "covbar-seg" in html
    assert "接口可枚举 49 条" in html and "平台折叠/仅 App 可见 40 条" in html and "平台计数 89 条" in html
    # 无差额时不渲染斜纹段
    full = charts.coverage_bar({"platform_total": 49, "enumerable": 49, "unreachable": 0})
    assert "平台折叠" not in full
    assert charts.coverage_bar({}) == ""


def test_theme_bars_and_aspect_stacked():
    themes = [
        {"title": "治愈共鸣", "count": 5, "sentiment": "正面"},
        {"title": "节奏吐槽", "count": 2, "sentiment": "负面"},
    ]
    html = charts.theme_bars(themes)
    assert "治愈共鸣" in html and "5 条" in html and "2 条" in html
    assert html.count("hbar-fill") == 2
    rows = [{"name": "内容与信息量", "count": 10, "share": 20.0, "pos": 6, "neu": 3, "neg": 1, "top_words": ["内容", "干货"]}]
    a = charts.aspect_stacked(rows)
    assert "内容与信息量" in a and a.count("stack-seg") == 3 and "内容、干货" in a
    assert charts.theme_bars([]) == "" and charts.aspect_stacked([]) == ""


def test_daily_and_danmaku_bars_svg():
    days = [{"date": "2026-12-22", "count": 10}, {"date": "2026-12-23", "count": 30}, {"date": "2026-12-24", "count": 5}]
    html = charts.daily_bars(days)
    assert html.count("<rect") == 3 and "2026-12-22：10 条" in html
    dm = charts.danmaku_bars([{"range": "0-10%", "count": 3}, {"range": "10-20%", "count": 9}, {"range": "20-30%", "count": 1}])
    assert dm.count("<rect") == 3 and "峰值在 10-20%（9 条）" in dm
    assert charts.daily_bars([]) == "" and charts.danmaku_bars([]) == ""


def test_top_comment_bars():
    html = charts.top_comment_bars([{"content": "讲得很好", "like_count": 163}, {"content": "一般", "like_count": 41}])
    assert "讲得很好" in html and "163 赞" in html and "41 赞" in html
    assert charts.top_comment_bars([]) == ""


def test_generated_html_report_contains_charts(tmp_path, monkeypatch):
    from datetime import date

    from sqlalchemy import select

    from vid_insights import db as db_mod
    from vid_insights.models import Comment, IngestCoverage, Work, WorkMetricsSnapshot
    from vid_insights.pipeline.report import generate_report
    from vid_insights.settings import get_settings

    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("VID_INSIGHTS_DB_URL", f"sqlite:///{tmp_path / 'c.db'}")
    get_settings.cache_clear()
    db_mod.engine = None
    db_mod.SessionLocal = None
    db_mod.init_db()
    try:
        with db_mod.session_scope() as s:
            w = Work(platform="bilibili", work_id="BVCHART", title="图表测试", author_name="UP", duration_s=100)
            s.add(w)
            s.flush()
            for i in range(12):
                s.add(Comment(platform="bilibili", comment_id=f"k{i}", work_fk=w.id, author_name=f"u{i}",
                              content=("讲得很清楚内容有用" if i % 2 else "节奏太拖了"), like_count=50 - i, reply_count=0,
                              published_at=__import__("datetime").datetime(2026, 12, 20 + i % 3)))
            s.add(WorkMetricsSnapshot(work_fk=w.id, snap_date=date(2026, 1, 1), play=10000, like=500, coin=100,
                                      favorite=200, share=10, reply=60, danmaku_count=30))
            s.add(IngestCoverage(work_fk=w.id, run_id="ingest-c", requested=1000, fetched=12, top_level=12, replies=0,
                                 server_total=60, coverage="target_reached", coverage_ratio=20.0, capped=False, auth="login", note=""))
            s.flush()
            pk = w.id
        rep = generate_report(pk, use_llm=False)
        html = (tmp_path / "reports" / f"{rep['run_id']}.html").read_text(encoding="utf-8")
        assert "chart-donut" in html and "covbar" in html          # 情绪环 + 覆盖率条
        assert "chart-hbars" in html and "主题分布" in html        # 主题/讨论面条形
        assert "评论量按天分布" in html and "chart-svg" in html     # 按天柱状图
        assert "数据总览" in html and "平台计数" in html
    finally:
        db_mod.engine = None
        db_mod.SessionLocal = None
        get_settings.cache_clear()


def test_timeline_and_keywords_and_sentiment_compare():
    tl = [
        {"start_s": 0, "count": 75, "level": 100.0},
        {"start_s": 10, "count": 10, "level": 13.3},
        {"start_s": 20, "count": 3, "level": 4.0},
    ]
    html = charts.danmaku_timeline(tl, 0, 558)
    assert "<polyline" in html and "<polygon" in html and "峰值 0:00 · 75 条" in html
    assert "9:18" in html  # 结束刻度
    assert "data-dm-peak-s" not in html and "跳转" not in html  # 只展示密度，不做峰值跳转
    assert charts.danmaku_timeline([{"start_s": 0, "count": 0, "level": 0}], None, 10) == ""

    kw = charts.keyword_bars(["治愈", "节奏", "内容"])
    assert "治愈" in kw and "节奏" in kw and kw.count("kw-chip") == 3
    assert charts.keyword_bars([]) == ""

    sc = charts.sentiment_compare({"pos": 10, "neu": 20, "neg": 2}, {"pos": 3, "neu": 15, "neg": 1})
    assert "评论 10" in sc and "弹幕 3" in sc and sc.count("ch-hb-row") == 3
    assert charts.sentiment_compare(None, None) == ""
