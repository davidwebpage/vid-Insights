"""Trace JSONL 解析与记录器单测（不需要网络与数据库）。"""

from __future__ import annotations

import json

from vid_insights.pipeline.trace import TraceRecorder, parse_trace


def _recorder(tmp_path, kind="report"):
    return TraceRecorder("run-1", tmp_path, kind)


def test_recorder_writes_tree_with_attrs_and_tokens(tmp_path):
    rec = _recorder(tmp_path)
    root = rec.begin("agent.run", kind="pipeline", detail="开始", attrs={"mode": "test"})
    llm = rec.begin("llm.themes", kind="llm", parent=root, attrs={"model": "m"})
    rec.end(llm, detail="6 主题", tokens_in=120, tokens_out=40, attrs={"themes": ["a", "b"]})
    rec.end(root)
    rec.finish("ok", note="6 主题")

    lines = [json.loads(x) for x in rec.path.read_text(encoding="utf-8").splitlines()]
    types = [x["type"] for x in lines]
    assert types == ["run_start", "node_begin", "node_begin", "node_end", "node_end", "run_end"]

    out = parse_trace(rec.path)
    meta, nodes = out["meta"], out["nodes"]
    assert meta["run_id"] == "run-1"
    assert meta["kind"] == "report"
    assert meta["status"] == "ok"
    assert meta["note"] == "6 主题"
    assert meta["tokens_in"] == 120 and meta["tokens_out"] == 40
    assert meta["node_count"] == 2
    assert meta["duration_ms"] is not None and meta["duration_ms"] >= 0

    by_name = {n["name"]: n for n in nodes}
    assert by_name["llm.themes"]["parent"] == by_name["agent.run"]["node_id"]
    assert by_name["llm.themes"]["status"] == "ok"
    assert by_name["llm.themes"]["tokens_in"] == 120
    assert by_name["llm.themes"]["attrs"] == {"model": "m", "themes": ["a", "b"]}
    assert by_name["agent.run"]["attrs"] == {"mode": "test"}
    assert by_name["llm.themes"]["started_at"] and by_name["llm.themes"]["ended_at"]


def test_parse_trace_reads_legacy_file_without_attrs(tmp_path):
    """老格式（无 attrs、无结束时间）也要能解析：缺的字段为 None / 空。"""
    path = tmp_path / "legacy.jsonl"
    path.write_text(
        "\n".join(
            [
                json.dumps({"type": "run_start", "run_id": "old", "kind": "ingest", "ts": "2026-12-25T09:00:00.000+00:00"}),
                json.dumps({"type": "node_begin", "node_id": 1, "parent": None, "kind": "adapter", "name": "a", "detail": "", "ts": "2026-12-25T09:00:00.100+00:00"}),
                json.dumps({"type": "node_end", "node_id": 1, "status": "failed", "detail": "boom", "ms": 250, "tokens_in": 0, "tokens_out": 0, "ts": "2026-12-25T09:00:00.350+00:00"}),
                json.dumps({"type": "run_end", "status": "failed", "note": "x", "tokens_in": 0, "tokens_out": 0, "ts": "2026-12-25T09:00:00.400+00:00"}),
            ]
        ),
        encoding="utf-8",
    )
    out = parse_trace(path)
    node = out["nodes"][0]
    assert node["status"] == "failed"
    assert node["ms"] == 250
    assert node["attrs"] == {}
    assert out["meta"]["duration_ms"] == 400


def test_parse_trace_tolerates_broken_lines_and_unfinished_nodes(tmp_path):
    path = tmp_path / "broken.jsonl"
    path.write_text(
        "\n".join(
            [
                json.dumps({"type": "run_start", "run_id": "r", "kind": "report", "ts": "2026-12-25T09:00:00.000+00:00"}),
                "{ not json",
                json.dumps({"type": "node_begin", "node_id": 1, "parent": None, "kind": "llm", "name": "llm.themes", "detail": "", "ts": "2026-12-25T09:00:00.000+00:00"}),
            ]
        ),
        encoding="utf-8",
    )
    out = parse_trace(path)
    assert out["meta"]["status"] == "running"  # 没有 run_end
    assert out["nodes"][0]["status"] == "running"
    assert out["nodes"][0]["ms"] is None
    assert out["meta"]["node_count"] == 1


def test_three_level_nesting_and_attr_merge(tmp_path):
    """采集链的典型三层结构：作品信息 → WBI 密钥 → 一级评论，attrs 按 begin/end 合并。"""
    rec = _recorder(tmp_path, kind="ingest")
    root = rec.begin("bilibili.fetch_work", kind="adapter", attrs={"bvid": "BV1"})
    wbi = rec.begin("bilibili.fetch_wbi_keys", kind="adapter", parent=root, attrs={"endpoint": "nav"})
    rec.end(wbi, detail="就绪", attrs={"requests": 1})
    c = rec.begin("bilibili.fetch_comments", kind="adapter", parent=wbi, attrs={"endpoint": "wbi/main"})
    rec.end(c, detail="3 条", attrs={"fetched": 3})
    rec.end(root)
    rec.finish("ok", note="x")

    out = parse_trace(rec.path)
    by_name = {n["name"]: n for n in out["nodes"]}
    assert by_name["bilibili.fetch_comments"]["parent"] == by_name["bilibili.fetch_wbi_keys"]["node_id"]
    assert by_name["bilibili.fetch_wbi_keys"]["parent"] == by_name["bilibili.fetch_work"]["node_id"]
    assert by_name["bilibili.fetch_wbi_keys"]["attrs"] == {"endpoint": "nav", "requests": 1}
