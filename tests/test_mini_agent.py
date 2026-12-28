"""示例与学习文档的回归测试：mini_agent 必须可运行、可导入；开源包装要素必须存在。"""

from __future__ import annotations

import importlib.util
import json
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MINI_PATH = ROOT / "examples" / "mini_agent.py"


def _load_mini():
    import sys

    name = "mini_agent_under_test"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, MINI_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module  # dataclasses 需要通过 sys.modules 找到所在模块
    spec.loader.exec_module(module)
    return module


def test_mini_agent_file_exists_and_is_standalone():
    assert MINI_PATH.exists()
    src = MINI_PATH.read_text(encoding="utf-8")
    # 只依赖标准库：不 import 项目包，也不需要数据库 / 网络 / API Key
    imports = set(re.findall(r"^(?:from|import)\s+([a-zA-Z_][\w]*)", src, re.M))
    assert imports <= {"__future__", "argparse", "json", "re", "sys", "tempfile", "threading", "time", "urllib", "uuid", "dataclasses", "datetime", "pathlib"}
    assert "from vid_insights" not in src and "import vid_insights" not in src


def test_mini_agent_demo_runs_all_scenarios(tmp_path):
    mini = _load_mini()
    assert mini.run_demo(tmp_path) == 0
    traces = sorted((tmp_path / "traces").glob("*.jsonl"))
    assert len(traces) >= 7  # 6 个场景 + 场景 3 的写入会话
    # 每个 trace 都能被解析，且至少覆盖这些治理节点
    names = set()
    for path in traces:
        parsed = mini.parse_trace(path)
        assert parsed["meta"]["node_count"] >= 8
        names |= {n["name"] for n in parsed["nodes"]}
    assert {"agent.policy", "agent.think", "agent.answer", "agent.compress", "agent.budget_stop", "agent.repeat_stop", "skill.load", "memory.recall", "memory.write"} <= names


def test_mini_agent_skill_routing_and_whitelist_units(tmp_path):
    mini = _load_mini()
    mini.STATE_DIR = tmp_path
    assert [c["name"] for c in mini.route_skills("帮我做个开销复盘") if c["selected"]] == ["spending_review"]
    assert [c["name"] for c in mini.route_skills("帮我记一笔") if c["selected"]] == ["record_expense"]
    assert mini.route_skills("你好")[0]["selected"] is False
    loaded = [s for s in mini.SKILLS if s.name == "record_expense"]
    allowed = [t["name"] for t in mini._merge_tool_whitelist(loaded)]
    assert allowed == ["list_transactions", "add_transaction"]  # 写操作的 Skill 不允许汇总工具


def test_mini_agent_feedback_truncation_is_valid_json(tmp_path):
    mini = _load_mini()
    big = [{"i": i, "text": "很长的内容" * 50} for i in range(30)]
    fb = mini._tool_result_feedback("search_transactions", big)
    data = json.loads(fb)
    assert data["truncated"] is True and "不完整" in data["note"]
    # 小结果不截断、不标记
    small = json.loads(mini._tool_result_feedback("search_transactions", {"ok": True}))
    assert "truncated" not in small


def test_license_and_packaging_metadata():
    lic = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert lic.startswith("MIT License") and "WITHOUT WARRANTY OF ANY KIND" in lic
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'name = "vid-insights"' in pyproject
    assert 'license = { text = "MIT" }' in pyproject
    assert 'vid-insights = "vid_insights.cli:main"' in pyproject
    assert "vidpulse" not in pyproject.lower()  # 已统一为 vid-insights / vid_insights，不再保留旧别名


def test_design_guide_exists_and_line_refs_are_valid():
    guide = (ROOT / "docs" / "AGENT-DESIGN.md").read_text(encoding="utf-8")
    for needle in ("## 2. Loop", "## 3. Tool", "## 4. Skill", "## 5. Context", "## 6. Memory", "## 7. Trace", "## 8. Governance", "examples/mini_agent.py"):
        assert needle in guide, needle
    agent_lines = (ROOT / "src" / "vid_insights" / "pipeline" / "agent.py").read_text(encoding="utf-8").splitlines()
    refs = re.findall(r"agent\.py:(\d+)(?:-(\d+))?", guide)
    assert len(refs) >= 25
    for start, end in refs:
        a, b = int(start), int(end or start)
        assert 1 <= a <= b <= len(agent_lines), (a, b)
    # 文档中提到的关键节点名在真实代码里存在
    for node in ("agent.intent", "memory.recall", "skill.route", "skill.load", "agent.load_tools", "agent.load_history", "agent.policy", "agent.think", "agent.verify", "agent.compress", "agent.budget_stop", "agent.context_stop", "memory.write", "agent.answer"):
        assert f'"{node}"' in "\n".join(agent_lines), node


def test_readme_links_guide_and_license():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "docs/AGENT-DESIGN.md" in readme and "examples/mini_agent.py" in readme and "LICENSE" in readme
    assert (ROOT / "docs" / "AGENT-DESIGN.md").exists() and (ROOT / "LICENSE").exists()


def test_cli_help_shows_vid_insights_name():
    from vid_insights import cli

    # --help 会触发 argparse 打印并 SystemExit(0)；这里只验证 prog 文案与命令名来自同一入口
    import inspect

    src = inspect.getsource(cli.main)
    assert 'prog="vid-insights"' in src
