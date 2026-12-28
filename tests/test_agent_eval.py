"""golden set / 真实模型评测脚本的离线自测（不调用真实模型）。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_eval_module():
    spec = importlib.util.spec_from_file_location("agent_eval", ROOT / "examples" / "agent_eval.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_golden_set_schema_and_skill_coverage():
    mod = _load_eval_module()
    doc, cases = mod.load_golden()
    assert doc["version"] == 1
    assert len(cases) >= 10
    ids = [c["id"] for c in cases]
    assert len(ids) == len(set(ids))
    for c in cases:
        assert c["question"].strip()
        assert isinstance(c.get("expect"), dict) and c["expect"], c["id"]

    covered = {s for c in cases for s in (c["expect"].get("skills_any") or [])}
    assert {"work_overview", "audience_voice", "compare_works", "health_trend", "report_builder"} <= covered
    # 必须有「闲聊不调工具」与「缺数据如实说」两类反向用例
    assert any(c["expect"].get("no_tools") for c in cases)
    assert any("unknown_bv" == c["id"] for c in cases)
    assert any("small_sample" == c["id"] for c in cases)


def test_evaluate_checks_pass_and_fail():
    mod = _load_eval_module()
    case = {
        "id": "x",
        "question": "q",
        "expect": {"skills_any": ["a"], "tools_any": ["t"], "answer_regex_all": ["\\d+"], "max_rounds": 3},
    }
    out = {
        "answer": "播放 12 条",
        "skills": [{"name": "a"}],
        "tool_calls": [{"tool": "t", "status": "ok"}],
        "rounds": 2,
        "verification": {"status": "ok"},
    }
    checks = mod.evaluate(case, out)
    assert all(c["ok"] for c in checks), checks

    out_bad = dict(out, verification={"status": "failed", "issues": ["数字 99 找不到出处"]})
    checks_bad = mod.evaluate(case, out_bad)
    assert [c["check"] for c in checks_bad if not c["ok"]] == ["verify_not_failed"]

    checks_err = mod.evaluate(case, {}, "ValueError: boom")
    assert not any(c["ok"] for c in checks_err)


def test_eval_script_is_not_part_of_offline_pytest():
    """评测脚本必须显式调用真实模型：--list 可以离线跑，且脚本不自动在 import 时发请求。"""
    mod = _load_eval_module()
    assert mod.main(["--list"]) == 0
