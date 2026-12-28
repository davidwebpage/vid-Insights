"""Web 静态资源回归：站点图标必须存在且在页面头部声明（之前没有 favicon，浏览器显示默认地球图标）。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from vid_insights.api.main import app

client = TestClient(app)


def test_index_declares_site_icons():
    r = client.get("/")
    assert r.status_code == 200
    html = r.text
    assert 'rel="icon"' in html and "favicon.svg" in html
    assert 'rel="apple-touch-icon"' in html and "apple-touch-icon.png" in html
    assert 'rel="icon" href="favicon.ico' in html


def test_icon_assets_are_served_with_right_types():
    svg = client.get("/favicon.svg")
    assert svg.status_code == 200 and svg.headers["content-type"].startswith("image/svg+xml")
    assert "<svg" in svg.text and "linearGradient" in svg.text
    ico = client.get("/favicon.ico")
    assert ico.status_code == 200 and "icon" in ico.headers["content-type"]
    assert ico.content[:4] == b"\x00\x00\x01\x00"  # ICO 魔数
    for path in ("/favicon-32.png", "/favicon-48.png", "/favicon-192.png", "/apple-touch-icon.png"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert r.headers["content-type"] == "image/png"
        assert r.content[:8] == b"\x89PNG\r\n\x1a\n"


def test_report_page_view_and_entry_exist():
    """看板只保留报告入口，完整报告在独立 #/report 页。"""
    r = client.get("/")
    assert r.status_code == 200
    html = r.text
    assert 'id="view-report"' in html
    assert 'id="crumbs"' in html
    assert 'id="report-entry"' in html
    assert 'id="open-report-page"' in html
    assert 'id="report-page-body"' in html
    assert 'id="report-page-print"' in html
    assert 'id="back-to-launch"' not in html  # 已由面包屑返回取代
    # 侧栏不再有重复的分析报告入口（从洞察记录进入）
    assert 'data-r="report"' not in html


def test_report_print_button_opens_standalone_html():
    """打印 / 导出按钮打开独立 HTML 报告页，而不是在当前报告页直接 window.print()。"""
    js = client.get("/app.js").text
    assert "window.print()" not in js
    assert "/api/reports/${encodeURIComponent(runId)}/html" in js
