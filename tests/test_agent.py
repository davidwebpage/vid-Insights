"""Agent 会话单测：注入假模型，验证多轮循环、预算治理与 Trace 结构（不碰网络）。"""

from __future__ import annotations

import json

from vid_insights.pipeline.agent import MAX_ROUNDS, ask
from vid_insights.settings import get_settings


class FakeChat:
    """按脚本依次返回模型输出，并记录收到的 messages。"""

    def __init__(self, script, usage=(100, 20)):
        self.script = list(script)
        self.calls: list[list[dict]] = []

    def __call__(self, messages, max_tokens):
        self.calls.append(messages)
        item = self.script.pop(0) if self.script else {"answer": "（兜底回答）"}
        text = json.dumps(item, ensure_ascii=False)
        return text, {"prompt_tokens": self.usage[0], "completion_tokens": self.usage[1]}

    usage = (100, 20)


def test_ask_tool_then_answer_traces_full_chain(tmp_path, monkeypatch):
    fake = FakeChat(
        [
            {"thought": "先看有哪些作品", "action": {"tool": "list_works", "arguments": {"limit": 3}}},
            {"thought": "信息够了", "answer": "库里暂时还没有已采集的作品。"},
        ]
    )
    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    out = ask("库里有哪些视频？各自互动数据怎么样？", chat_fn=fake)

    assert out["answer"].startswith("库里暂时")
    assert out["rounds"] == 2
    assert out["tool_calls"][0]["tool"] == "list_works"
    assert out["tokens_in"] == 200 and out["tokens_out"] == 40

    # Trace 结构：意图识别 → 记忆召回 → Skill 路由 → 读取 Skill → 读取工具集 → 载入历史上下文 → 思考1 → 工具 → 思考2 → 记忆写入 → 结果交付
    from pathlib import Path

    from vid_insights.pipeline.trace import parse_trace

    parsed = parse_trace(Path(out["run_id"] and tmp_path / "traces" / f"{out['run_id']}.jsonl"))
    names = [n["name"] for n in parsed["nodes"]]
    assert names[:3] == ["agent.intent", "memory.recall", "skill.route"]
    # 问题同时命中「作品概览」与「多视频横向对比」两个 Skill，各自有一个读取节点
    assert names[3:5] == ["skill.load", "skill.load"]
    assert names[5:] == ["agent.load_tools", "agent.load_history", "agent.policy", "agent.think", "tool.list_works", "agent.think", "agent.verify", "memory.write", "agent.answer"]
    by_name = {n["name"]: n for n in parsed["nodes"]}
    thinks = [n for n in parsed["nodes"] if n["name"] == "agent.think"]
    think1, think2 = thinks
    assert think1["kind"] == "llm" and think1["attrs"]["round"] == 1
    assert think2["attrs"]["round"] == 2
    tool_node = by_name["tool.list_works"]
    assert tool_node["kind"] == "tool"
    assert tool_node["parent"] == think1["node_id"]
    assert parsed["meta"]["tokens_in"] == 200
    # 「库里有什么视频」命中 work_overview Skill，方法论原文进入了系统提示词
    assert by_name["skill.route"]["kind"] == "skill"
    assert set(by_name["skill.route"]["attrs"]["selected"]) == {"work_overview", "compare_works"}
    loaded = [n for n in parsed["nodes"] if n["name"] == "skill.load"]
    assert {n["attrs"]["skill"] for n in loaded} == {"work_overview", "compare_works"}
    assert all(n["status"] == "ok" and n["kind"] == "skill" for n in loaded)
    sys_prompt = fake.calls[0][0]["content"]
    assert "本次已载入的 Skill" in sys_prompt and "作品概览与指标速览" in sys_prompt and "多视频横向对比" in sys_prompt
    # 白名单：work_overview 不允许 generate_report
    assert "generate_report" not in by_name["agent.load_tools"]["attrs"]["tools"]
    # 工具结果真实回传给了模型（第 2 轮的 messages 里要有工具反馈）
    assert "tool" in json.dumps(fake.calls[-1])


def test_ask_budget_stop_when_model_never_answers(tmp_path, monkeypatch):
    script = [{"thought": "再查一次", "action": {"tool": "list_works", "arguments": {}}} for _ in range(10)]
    fake = FakeChat(script, usage=(500, 100))
    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    out = ask("随便问点什么", chat_fn=fake, max_rounds=3, max_tokens_total=100000)

    # 重复调用检测触发后强制作答；最终仍有回答
    assert out["answer"], "预算耗尽后仍应有最终回答"
    from pathlib import Path

    from vid_insights.pipeline.trace import parse_trace

    parsed = parse_trace(Path(tmp_path / "traces" / f"{out['run_id']}.jsonl"))
    names = [n["name"] for n in parsed["nodes"]]
    assert "agent.budget_stop" in names or "agent.repeat_stop" in names


def test_ask_unknown_tool_and_recovery(tmp_path, monkeypatch):
    fake = FakeChat(
        [
            {"thought": "调个不存在的工具", "action": {"tool": "hack_db", "arguments": {}}},
            {"thought": "换个正确的", "action": {"tool": "list_works", "arguments": {}}},
            {"thought": "好了", "answer": "完成。"},
        ]
    )
    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    out = ask("测试未知工具恢复", chat_fn=fake)
    statuses = [tc["status"] for tc in out["tool_calls"]]
    assert statuses == ["failed", "ok"]
    assert out["answer"] == "完成。"
    assert out["rounds"] == 3


def test_ask_rejects_empty_question_and_missing_llm(tmp_path, monkeypatch):
    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        ask("   ", chat_fn=FakeChat([]))
        raise AssertionError("空问题应当被拒绝")
    except ValueError as exc:
        assert "问题" in str(exc)


def test_tool_result_feedback_truncation_stays_valid_json():
    from vid_insights.pipeline.agent import FEEDBACK_MAX_CHARS, _tool_result_feedback

    long = [{"content": "x" * 300, "author": "u"}] * 40
    fb = _tool_result_feedback("search_comments", long)
    data = json.loads(fb)  # 截断后必须仍是合法 JSON（回归：截断后二次解析崩溃）
    assert data["tool"] == "search_comments"
    assert "截断" in data.get("note", "")


# ======================================================================
# Skill / 记忆 / 上下文压缩 / 流式事件
# ======================================================================


def test_skill_routing_picks_methodology_by_question():
    from vid_insights.pipeline import skills

    assert [s.name for s in skills.select_skills("BV1GJ411x7h7 的弹幕高能点在哪？观众主要在聊什么？")] == ["audience_voice"]
    assert "health_trend" in [s.name for s in skills.select_skills("BV1GJ411x7h7 的互动数据健康吗？有什么预警？")]
    assert "compare_works" in [s.name for s in skills.select_skills("对比库里所有视频：哪个互动率最高？")]
    assert "report_builder" in [s.name for s in skills.select_skills("帮我生成一份分析报告")]
    assert skills.select_skills("你好呀") == []
    # 每个 Skill 都有触发词、白名单工具与正文
    for sk in skills.load_skills():
        assert sk.triggers and sk.tools and len(sk.body) > 100
        assert all(t in __import__("vid_insights.pipeline.agent", fromlist=["TOOL_MAP"]).TOOL_MAP for t in sk.tools)


def test_ask_without_skill_match_skips_load_and_uses_all_tools(tmp_path, monkeypatch):
    fake = FakeChat([{"thought": "打招呼", "answer": "你好！"}])
    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    out = ask("你好呀", chat_fn=fake)
    assert out["skills"] == []
    from pathlib import Path

    from vid_insights.pipeline.trace import parse_trace

    parsed = parse_trace(Path(tmp_path / "traces" / f"{out['run_id']}.jsonl"))
    by_name = {n["name"]: n for n in parsed["nodes"]}
    assert by_name["skill.load"]["status"] == "skipped"
    assert "generate_report" in by_name["agent.load_tools"]["attrs"]["tools"]
    assert "本次已载入的 Skill" not in fake.calls[0][0]["content"]


def test_ask_enforces_skill_tool_whitelist(tmp_path, monkeypatch):
    fake = FakeChat(
        [
            {"thought": "想直接生成报告", "action": {"tool": "generate_report", "arguments": {"work_pk": 1}}},
            {"thought": "换成搜索评论", "action": {"tool": "search_comments", "arguments": {"work_pk": 99999}}},
            {"thought": "如实说明", "answer": "作品不存在。"},
        ]
    )
    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    out = ask("观众的弹幕高能点在哪？", chat_fn=fake)
    statuses = [tc["status"] for tc in out["tool_calls"]]
    assert statuses[0] == "denied"  # audience_voice 白名单里没有 generate_report
    assert out["tool_calls"][0]["tool"] == "generate_report"
    assert out["tool_calls"][1]["tool"] == "search_comments"  # 在白名单内，进入真实执行（作品不存在 → failed）
    assert statuses[1] == "failed"
    # 拒绝信息被回传给模型，而不是抛异常中断
    assert "白名单" in json.dumps(fake.calls[1], ensure_ascii=False)


def test_memory_write_then_recall_across_sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    from vid_insights.pipeline import memory

    assert memory.extract("今天天气不错") == []
    items = memory.extract("请记住：回答时先给结论，再用列表列数字，不要用表格")
    assert items and items[0]["kind"] == "preference"
    assert memory.save(items)
    assert memory.save(items) == []  # 去重
    assert any("先给结论" in m["content"] for m in memory.recall("帮我分析一下"))

    fake = FakeChat([{"thought": "好的", "answer": "收到。"}])
    out = ask("以后回答都先给结论", chat_fn=fake)
    assert out["memories_recalled"] >= 1
    assert any("以后回答都先给结论" in m["content"] for m in out["memories_saved"])
    assert "用户长期记忆" in fake.calls[0][0]["content"]


def test_context_compression_folds_old_rounds_and_is_traced(tmp_path, monkeypatch):
    script = [
        {"thought": "先列作品", "action": {"tool": "list_works", "arguments": {"limit": 3}}},
        {"thought": "再查一次", "action": {"tool": "list_works", "arguments": {"limit": 5}}},
        {"thought": "看看统计", "action": {"tool": "get_work_stats", "arguments": {"work_pk": 99999}}},
        {"thought": "够了", "answer": "完成。"},
    ]
    fake = FakeChat(script)
    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    out = ask("对比所有视频", chat_fn=fake, max_rounds=6)
    assert out["compressions"] >= 1
    # 第 4 轮模型看到的 messages：历史被折叠成一条摘要 + 最近 2 轮原文
    last_msgs = fake.calls[-1]
    assert any(m["content"].startswith("[历史已压缩]") for m in last_msgs)
    assert len(last_msgs) < 2 + 1 + 4 + 2
    from pathlib import Path

    from vid_insights.pipeline.trace import parse_trace

    parsed = parse_trace(Path(tmp_path / "traces" / f"{out['run_id']}.jsonl"))
    comp = [n for n in parsed["nodes"] if n["name"] == "agent.compress"]
    assert comp and comp[0]["attrs"]["folded_messages"] >= 2
    assert comp[0]["attrs"]["removed_chars"] > 0


def test_parse_failure_counter_actually_stops_after_two(tmp_path, monkeypatch):
    """坏 JSON（{ 开头但解析失败）连续两次 → 中断；纯 Markdown 文本 → 降级为直接回答。"""
    class BadJsonChat:
        def __init__(self):
            self.n = 0

        def __call__(self, messages, max_tokens):
            self.n += 1
            return '{"thought": "x", "answer": "截断', {"prompt_tokens": 10, "completion_tokens": 5}  # { 开头但被截断

    bad = BadJsonChat()
    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    out = ask("随便问问", chat_fn=bad)
    assert bad.n == 2  # 连续两次坏 JSON 即中断（旧版会一直重试到轮次上限）
    assert "无法解析" in out["answer"]


def test_non_json_markdown_output_degrades_to_answer(tmp_path, monkeypatch):
    """sensenova 偶发输出 Markdown 长文（内容正确、外壳不是 JSON）→ 直接当回答使用，不中断。"""
    from vid_insights.pipeline.agent import ask as _ask

    class MarkdownChat:
        def __call__(self, messages, max_tokens):
            return "# 我是数据问答 Agent\n\n## 工作流程\n- 接收问题\n- 调用工具\n- 输出报告", {"prompt_tokens": 10, "completion_tokens": 5}

    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    out = _ask("介绍一下你自己", chat_fn=MarkdownChat())
    assert "数据问答 Agent" in out["answer"]  # 内容直接透传为回答
    assert "无法解析" not in out["answer"]


def test_extract_json_tolerates_code_fence_and_braces_in_strings():
    from vid_insights.pipeline.agent import _extract_json

    assert _extract_json('好的：\n```json\n{"thought":"看 {a}","answer":"结论 {ok}"}\n```')["answer"] == "结论 {ok}"
    assert _extract_json('{"thought":"x","action":{"tool":"list_works","arguments":{"a":"}"}}}')["action"]["tool"] == "list_works"


def test_ask_stream_emits_ordered_events(tmp_path, monkeypatch):
    import queue

    from vid_insights.pipeline import agent as agent_mod

    fake = FakeChat(
        [
            {"thought": "先看作品", "action": {"tool": "list_works", "arguments": {"limit": 2}}},
            {"thought": "作答", "answer": "库里暂时没有已采集的作品。"},
        ]
    )
    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    q, cancel = agent_mod.ask_stream("库里有哪些视频？各自互动数据怎么样？", chat_fn=lambda messages, max_tokens=500, model=None: fake(messages, max_tokens))
    events = []
    while True:
        ev = q.get(timeout=5)
        if ev is agent_mod._DONE:
            break
        events.append(ev)
    types = [e["type"] for e in events]
    assert types[0] == "start" and types[-1] == "done"
    assert "thinking" in types and "thought" in types and "tool" in types and "answer" in types
    done = events[-1]["result"]
    assert done["answer"] == "库里暂时没有已采集的作品。"
    assert {s["name"] for s in done["skills"]} == {"work_overview", "compare_works"}
    began = [e for e in events if e["type"] == "node" and e["phase"] == "begin"]
    ended = [e for e in events if e["type"] == "node" and e["phase"] == "end"]
    assert len(began) == len(ended)
    assert any(e["name"] == "skill.load" for e in began)
    cancel()


def test_cancel_run_marks_trace_cancelled(tmp_path, monkeypatch):
    import threading
    import time

    from vid_insights.pipeline import agent as agent_mod

    started = threading.Event()

    def slow(messages, max_tokens):
        started.set()
        time.sleep(0.5)
        return json.dumps({"thought": "先查", "action": {"tool": "list_works", "arguments": {}}}, ensure_ascii=False), {"prompt_tokens": 10, "completion_tokens": 5}

    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    cancel_event = threading.Event()
    box = {}

    def run():
        box["out"] = ask("库里有哪些视频？各自互动数据怎么样？", chat_fn=slow, cancel_event=cancel_event)

    t = threading.Thread(target=run)
    t.start()
    assert started.wait(3)
    cancel_event.set()
    t.join(5)
    out = box["out"]
    assert out["cancelled"] is True
    from pathlib import Path

    from vid_insights.pipeline.trace import parse_trace

    parsed = parse_trace(Path(tmp_path / "traces" / f"{out['run_id']}.jsonl"))
    assert parsed["meta"]["status"] == "cancelled"
    assert "已取消" in parsed["meta"]["note"]
    think = [n for n in parsed["nodes"] if n["name"] == "agent.think"][0]
    assert think["status"] == "failed" and "取消" in think["detail"]


def test_sse_endpoint_streams_events_with_fake_model(tmp_path, monkeypatch):
    """走真实 FastAPI 路由：POST /api/agent/stream 应返回 text/event-stream 并逐条推送 data: JSON。"""
    from fastapi.testclient import TestClient

    from vid_insights.pipeline import agent as agent_mod

    fake = FakeChat(
        [
            {"thought": "先看作品", "action": {"tool": "list_works", "arguments": {"limit": 2}}},
            {"thought": "作答", "answer": "库里暂时没有已采集的作品。"},
        ]
    )
    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    monkeypatch.setattr(agent_mod.llm, "chat", lambda settings, messages, max_tokens=500, model=None: fake(messages, max_tokens))
    monkeypatch.setattr(agent_mod.llm, "llm_available", lambda settings: True)  # API 层无法注入 chat_fn，放行守卫

    from vid_insights.api.main import app

    client = TestClient(app)
    with client.stream("POST", "/api/agent/stream", json={"question": "库里有哪些视频？各自互动数据怎么样？"}) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        events = []
        for line in r.iter_lines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:]))
    types = [e["type"] for e in events]
    assert types[0] == "start" and types[-1] == "done"
    done = events[-1]["result"]
    assert done["answer"] == "库里暂时没有已采集的作品。"
    assert {s["name"] for s in done["skills"]} == {"work_overview", "compare_works"}
    # 没有任何异常事件
    assert "error" not in types


def test_sse_endpoint_rejects_empty_question():
    from fastapi.testclient import TestClient

    from vid_insights.api.main import app

    client = TestClient(app)
    r = client.post("/api/agent/stream", json={"question": "   "})
    assert r.status_code == 400


# ======================================================================
# 历史上下文：不再硬截断 8 条，按字符预算整理
# ======================================================================


def _hist(n, answer_len=30):
    out = []
    for i in range(n):
        out.append({"role": "user", "content": f"第{i}个问题：观众在聊什么？"})
        out.append({"role": "assistant", "content": ("回答要点。" * (answer_len // 5 + 1))[:answer_len] + f" 结尾标记{i}"})
    return out


def test_history_keeps_all_turns_within_budget():
    from vid_insights.pipeline.agent import build_history_context

    msgs, st = build_history_context(_hist(12, 30))  # 12 个来回 = 24 条，远超旧的 8 条上限
    assert st["turns_total"] == 12 and st["turns_folded"] == 0 and st["turns_kept_verbatim"] == 12
    assert st["messages_out"] == 24
    # 最早的提问和最近一条回答都在
    assert msgs[0]["content"] == "第0个问题：观众在聊什么？"
    assert "结尾标记0" in msgs[1]["content"] and "结尾标记11" in msgs[-1]["content"]


def test_history_folds_oldest_turns_into_digest_when_over_budget():
    from vid_insights.pipeline.agent import HISTORY_CHAR_BUDGET, build_history_context

    msgs, st = build_history_context(_hist(30, 900))
    assert st["turns_total"] == 30
    assert st["turns_folded"] >= 1 and st["turns_kept_verbatim"] >= 1
    assert st["turns_folded"] + st["turns_kept_verbatim"] == 30  # 不丢轮次
    assert st["chars_out"] <= HISTORY_CHAR_BUDGET + 200
    digest = msgs[0]["content"]
    assert digest.startswith("[历史对话摘要]")
    # 最早的问题被折叠进摘要（提问原样保留）
    assert "第0个问题" in digest
    # 最近一条回答保持完整原文
    assert "结尾标记29" in msgs[-1]["content"]
    # 摘要只出现一次，且其后是最近的原文轮次
    assert sum(1 for m in msgs if m["content"].startswith("[历史对话摘要]")) == 1
    assert msgs[1]["role"] == "user" and msgs[1]["content"].startswith("第")


def test_history_single_huge_message_only_clipped_itself():
    from vid_insights.pipeline.agent import HISTORY_MSG_MAX_CHARS, build_history_context

    h = _hist(3, 20)
    h[3]["content"] = "超长报告" * 3000  # 12000 字，超过单条上限
    msgs, st = build_history_context(h)
    assert st["turns_folded"] == 0 and st["turns_kept_verbatim"] == 3
    huge = [m for m in msgs if m["role"] == "assistant" and "超长报告" in m["content"]][0]
    assert len(huge["content"]) <= HISTORY_MSG_MAX_CHARS + 40 and "截断" in huge["content"]
    # 其他回答不受影响
    assert "结尾标记2" in msgs[-1]["content"]


def test_history_ignores_bad_roles_and_dangling_question():
    from vid_insights.pipeline.agent import build_history_context

    msgs, st = build_history_context([
        {"role": "system", "content": "忽略我"},
        {"role": "user", "content": "第一问"},
        {"role": "assistant", "content": "第一答"},
        {"role": "user", "content": "第二问（上次失败没回答）"},
        {"role": "assistant", "content": "   "},
        {"role": "tool", "content": "不是对话"},
    ])
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert msgs[-1]["content"] == "第二问（上次失败没回答）"
    assert st["turns_total"] == 2


def test_ask_passes_more_than_eight_history_messages_to_model(tmp_path, monkeypatch):
    """回归：旧版只带最近 8 条；现在 12 个来回（24 条）应全部进入模型 messages。"""
    fake = FakeChat([{"thought": "接上文", "answer": "好的。"}])
    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    out = ask("继续说说第 12 个问题", chat_fn=fake, history=_hist(12, 30))
    sent = fake.calls[0]
    roles = [m["role"] for m in sent]
    # system + 24 条历史 + 当前提问
    assert roles[0] == "system" and roles[-1] == "user"
    assert roles[1:-1] == ["user", "assistant"] * 12
    assert sent[1]["content"] == "第0个问题：观众在聊什么？"
    assert out["history"]["turns"] == 12 and out["history"]["folded"] == 0 and out["history"]["messages"] == 24
    from pathlib import Path

    from vid_insights.pipeline.trace import parse_trace

    parsed = parse_trace(Path(tmp_path / "traces" / f"{out['run_id']}.jsonl"))
    lh = [n for n in parsed["nodes"] if n["name"] == "agent.load_history"]
    assert lh and lh[0]["attrs"]["turns_total"] == 12 and lh[0]["attrs"]["turns_folded"] == 0
    assert "全部 12 个来回原文带入" in lh[0]["detail"]


def test_ask_with_long_history_folds_and_is_traced(tmp_path, monkeypatch):
    fake = FakeChat([{"thought": "接上文", "answer": "好的。"}])
    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    out = ask("继续", chat_fn=fake, history=_hist(30, 900))
    sent = fake.calls[0]
    assert sent[1]["content"].startswith("[历史对话摘要]") and "第0个问题" in sent[1]["content"]
    assert any("结尾标记29" in m["content"] for m in sent)
    assert out["history"]["turns"] == 30 and out["history"]["folded"] >= 1
    from pathlib import Path

    from vid_insights.pipeline.trace import parse_trace

    parsed = parse_trace(Path(tmp_path / "traces" / f"{out['run_id']}.jsonl"))
    lh = [n for n in parsed["nodes"] if n["name"] == "agent.load_history"][0]
    assert lh["attrs"]["turns_folded"] == out["history"]["folded"]
    assert "折叠为摘要" in lh["detail"]


def test_api_history_payload_does_not_cap_count():
    from vid_insights.api.main import AgentAskRequest, _history_payload

    req = AgentAskRequest(question="x", history=[{"role": "user", "content": f"q{i}"} for i in range(20)])
    assert len(_history_payload(req)) == 20


# ======================================================================
# 评论采集覆盖率：服务端截断不再被当成「抓完了」
# ======================================================================


def _fake_reply(i):
    return {"rpid": i, "like": i, "rcount": 0, "ctime": 1700000000, "member": {"uname": "u"}, "content": {"message": f"评论{i}"}}


def test_fetch_comments_detects_anonymous_three_item_cap(monkeypatch):
    from vid_insights.adapters.bilibili import BilibiliAdapter

    a = BilibiliAdapter(0.6, data_dir=None, cookie="")
    monkeypatch.setattr(a, "_get_json", lambda url, params=None: {"replies": [_fake_reply(1), _fake_reply(2), _fake_reply(3)], "cursor": {"is_end": True, "all_count": 1118, "pagination_reply": {}}})
    out = a.fetch_comments("117828535590612", max_comments=1000)
    st = a.last_comment_stats
    assert len(out) == 3
    assert st["capped"] is True and st["coverage"] == "capped_by_platform" and st["auth"] == "anonymous"
    assert st["server_total"] == 1118 and st["coverage_ratio"] == 0.3 and st["pages"] == 1
    assert "VID_INSIGHTS_BILI_COOKIE" in st["note"]
    a.close()


def test_fetch_comments_paginates_when_next_offset_present(monkeypatch):
    from vid_insights.adapters.bilibili import BilibiliAdapter

    a = BilibiliAdapter(0.6, data_dir=None, cookie="SESSDATA=fake")
    calls = {"n": 0}

    def fake(url, params=None):
        calls["n"] += 1
        n = calls["n"]
        base = (n - 1) * 20
        return {"replies": [_fake_reply(base + i) for i in range(1, 21)], "cursor": {"is_end": n >= 3, "all_count": 60, "pagination_reply": {"next_offset": str(base + 20)}}}

    monkeypatch.setattr(a, "_get_json", fake)
    out = a.fetch_comments("1", max_comments=1000)
    st = a.last_comment_stats
    assert len(out) == 60 and st["pages"] == 3 and st["capped"] is False and st["coverage"] == "complete"
    assert st["auth"] == "login" and a.logged_in is True
    # 目标量中途到达：整页只取到刚好够数，且明确是 target_reached 而不是「取全了」
    calls["n"] = 0
    out = a.fetch_comments("1", max_comments=45)
    st = a.last_comment_stats
    assert len(out) == 45 and st["fetched"] == 45 and st["coverage"] == "target_reached" and "调大评论上限" in st["note"]
    a.close()


def test_fetch_comments_dedupes_repeated_items_across_pages(monkeypatch):
    from vid_insights.adapters.bilibili import BilibiliAdapter

    a = BilibiliAdapter(0.6, data_dir=None, cookie="SESSDATA=fake")
    pages = [
        {"replies": [_fake_reply(1), _fake_reply(2)], "cursor": {"is_end": False, "all_count": 5, "pagination_reply": {"next_offset": "p2"}}},
        {"replies": [_fake_reply(2), _fake_reply(3)], "cursor": {"is_end": True, "all_count": 5, "pagination_reply": {}}},
    ]
    monkeypatch.setattr(a, "_get_json", lambda url, params=None: pages.pop(0))
    out = a.fetch_comments("1", max_comments=100)
    assert [c["comment_id"] for c in out] == ["1", "2", "3"]
    assert a.last_comment_stats["pages"] == 2
    a.close()


def test_reset_identity_falls_back_to_anonymous(monkeypatch):
    from vid_insights.adapters.bilibili import BilibiliAdapter

    a = BilibiliAdapter(0.6, data_dir=None, cookie="SESSDATA=x")
    assert a.logged_in and a.cookie_source == "login"
    buvid = a.reset_identity()
    assert a.logged_in is False and a.cookie_source == "anonymous" and buvid
    assert a._client.headers["Cookie"] == f"buvid3={buvid}"
    a.close()


# ======================================================================
# B 站扫码登录：Cookie 只落本机文件、接口只返回脱敏摘要
# ======================================================================


def test_login_qr_svg_is_generated_from_login_url():
    from vid_insights.api.main import _qr_svg

    svg = _qr_svg("https://account.bilibili.com/h5/account-h5/auth/scan-web?qrcode_key=abc123")
    assert svg.startswith("<svg") and "viewBox=" in svg and "<path" in svg
    assert svg == _qr_svg("https://account.bilibili.com/h5/account-h5/auth/scan-web?qrcode_key=abc123")
    assert svg != _qr_svg("https://account.bilibili.com/h5/account-h5/auth/scan-web?qrcode_key=zzz999")


def test_poll_qr_waiting_states_do_not_write_cookie(tmp_path, monkeypatch):
    from vid_insights.adapters import bili_login

    class FakeResp:
        def __init__(self, payload):
            self._payload = payload
            self.headers = {}
            self.status_code = 200

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, payload):
            self._payload = payload
            self.cookies = {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, *a, **k):
            return FakeResp(self._payload)

    monkeypatch.setattr(bili_login, "_client", lambda: FakeClient({"code": 0, "data": {"code": 86101, "message": "未扫码"}}))
    out = bili_login.poll_qr("k", tmp_path)
    assert out["status"] == "waiting_scan"
    assert not (tmp_path / bili_login.COOKIE_FILENAME).exists()

    monkeypatch.setattr(bili_login, "_client", lambda: FakeClient({"code": 0, "data": {"code": 86090, "message": "已扫码未确认"}}))
    assert bili_login.poll_qr("k", tmp_path)["status"] == "waiting_confirm"

    monkeypatch.setattr(bili_login, "_client", lambda: FakeClient({"code": 0, "data": {"code": 86038, "message": "二维码已失效"}}))
    assert bili_login.poll_qr("k", tmp_path)["status"] == "expired"


def test_poll_qr_success_saves_cookie_privately_and_returns_masked_summary(tmp_path, monkeypatch):
    from vid_insights.adapters import bili_login

    class FakeResp:
        def __init__(self, payload=None, cookies=()):
            self._payload = payload
            self.headers = {"set-cookie": ""}
            self._set_cookies = list(cookies)
            self.status_code = 200

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self):
            self.cookies = {"buvid3": "buv-xyz", "bili_jct": "jct-123"}
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, **kw):
            self.calls.append((url, kw))
            if "poll" in url:
                r = FakeResp({"code": 0, "data": {"code": 0, "url": "https://x"}})
                r.headers = {"set-cookie": ""}
                return r
            return FakeResp({"code": 0, "data": {"isLogin": True, "uname": "测试UP", "mid": 42}})

    fake = FakeClient()

    class RespWithCookies(FakeResp):
        def __init__(self, payload):
            super().__init__(payload)
            self.headers = {"set-cookie": "SESSDATA=secret-sess; Path=/; HttpOnly, DedeUserID=42; Path=/"}

    def patched_get(url, **kw):
        fake.calls.append((url, kw))
        if "poll" in url:
            return RespWithCookies({"code": 0, "data": {"code": 0, "url": "https://x"}})
        return FakeResp({"code": 0, "data": {"isLogin": True, "uname": "测试UP", "mid": 42}})

    fake.get = patched_get
    monkeypatch.setattr(bili_login, "_client", lambda: fake)
    out = bili_login.poll_qr("k", tmp_path)
    assert out["status"] == "success" and out["uname"] == "测试UP" and out["has_sessdata"] is True
    # 接口返回值（给前端的）绝不包含 Cookie 值
    assert "secret-sess" not in json.dumps(out, ensure_ascii=False)
    assert "buv-xyz" not in json.dumps(out, ensure_ascii=False)
    # 本机文件 0600，且内容含 SESSDATA
    path = tmp_path / bili_login.COOKIE_FILENAME
    assert path.exists() and (path.stat().st_mode & 0o777) == 0o600
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "SESSDATA=secret-sess" in saved["cookie"] and "bili_jct=jct-123" in saved["cookie"]
    # 适配器会自动读取扫码保存的登录态
    from vid_insights.adapters.bilibili import BilibiliAdapter

    a = BilibiliAdapter(0.6, data_dir=tmp_path)
    assert a.logged_in and a.cookie_source == "login" and "SESSDATA=secret-sess" in a._client.headers["Cookie"]
    a.close()
    # 退出登录删除本机文件
    assert bili_login.clear_cookie(tmp_path) is True
    assert bili_login.load_saved_cookie(tmp_path) is None


def test_reingest_runs_in_background_and_reports_progress(tmp_path, monkeypatch):
    """扫码登录成功后自动重采必须是后台任务：poll 立即返回，进度可轮询（旧版同步阻塞几十秒，前端看起来像没反应）。"""
    import time as _time

    import vid_insights.api.main as main
    from vid_insights.pipeline import ingest as ingest_mod
    from vid_insights.pipeline import report as report_mod

    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    monkeypatch.setattr(main, "_REINGEST", {"status": "idle"})

    def fake_ingest(bvid, max_comments=1000, max_danmaku=500):
        _time.sleep(0.4)
        return {"run_id": "ingest-x", "work_pk": 7, "bvid": bvid, "comments_fetched": 1000, "replies_fetched": 320, "comment_coverage": {"coverage": "target_reached", "coverage_ratio": 89.4, "server_total": 1118, "fetched": 1000}}

    monkeypatch.setattr(ingest_mod, "ingest_bilibili", fake_ingest)
    report_calls = []

    def fake_report(work_pk, use_llm=False, model=None):
        report_calls.append((work_pk, use_llm, model))
        return {"run_id": "report-x", "themes": [1, 2, 3], "stats": {"neg_ratio": 9.8}}

    monkeypatch.setattr(report_mod, "generate_report", fake_report)

    t0 = _time.time()
    assert main._start_reingest("BV1WTUrz8E1i", 1000, 500, use_llm=True, model="Qwen/Qwen3-8B") is True
    assert _time.time() - t0 < 0.3  # 立即返回，不阻塞
    st = main.bili_reingest_status()
    assert st["status"] == "running" and st["phase"] == "ingest"
    # 同一时间只允许一个重采任务
    assert main._start_reingest("BV1WTUrz8E1i", 1000, 500) is False
    for _ in range(50):
        st = main.bili_reingest_status()
        if st["status"] != "running":
            break
        _time.sleep(0.05)
    assert st["status"] == "done" and st["phase"] == "done"
    assert st["comments"] == 1000 and st["replies"] == 320 and st["server_total"] == 1118
    assert st["coverage"]["coverage"] == "target_reached" and st["report_run_id"] == "report-x" and st["themes"] == 3
    # 登录重采后的自动报告要沿用主界面的 LLM 开关与模型选择，不能静默退回规则版
    assert report_calls == [(7, True, "Qwen/Qwen3-8B")]


# ======================================================================
# 回答核验（agent.verify）：数字/引文必须能在本轮工具结果里找到出处
# ======================================================================


def test_verify_answer_checks_numbers_quotes_and_derived_values():
    from vid_insights.pipeline.agent import verify_answer

    ev = [{"tool": "get_work_stats", "arguments": {"work_pk": 1},
           "result": {"play": 10000, "like": 560, "title": "测试视频", "top_comment": "这个视频真的太好看了"}}]

    ok = verify_answer("播放 10000，点赞 560，占比 5.6%；热评说「这个视频真的太好看了」。", ev)
    assert ok["status"] == "ok", ok
    assert ok["numbers_checked"] >= 3 and ok["numbers_unmatched"] == []
    assert ok["quotes_checked"] == 1 and ok["quotes_unmatched"] == []

    bad = verify_answer("播放 99999，点赞 560。", ev)
    assert bad["status"] == "failed" and bad["numbers_unmatched"] == ["99999"]
    assert any("99999" in x for x in bad["issues"])

    bad_quote = verify_answer("观众说「这句话根本没出现过」。", ev)
    assert bad_quote["status"] == "failed" and bad_quote["quotes_unmatched"]

    # 没有工具证据（闲聊）、或没有可核对的数字/引文 → skipped，不触发修改
    assert verify_answer("你好！", [])["status"] == "skipped"
    assert verify_answer("回答里没有数字也没有引号。", ev)["status"] == "skipped"


def test_ask_verify_retries_once_then_returns_corrected_answer(tmp_path, monkeypatch):
    fake = FakeChat(
        [
            {"thought": "先列作品", "action": {"tool": "list_works", "arguments": {"limit": 2}}},
            {"thought": "作答", "answer": "库里共有 1 个作品，评论 170 条。"},  # 工具返回空列表 → 数字无出处
            {"thought": "改正", "answer": "库里暂时没有已采集的作品。"},
        ]
    )
    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    out = ask("库里有哪些视频？", chat_fn=fake)

    assert out["answer"] == "库里暂时没有已采集的作品。"
    assert out["rounds"] == 3
    assert out["verification"]["status"] == "skipped"
    # 第二次请求的上下文里带着核验未通过的反馈
    assert "自动校验未通过" in json.dumps(fake.calls[-1], ensure_ascii=False)

    from pathlib import Path

    from vid_insights.pipeline.trace import parse_trace

    parsed = parse_trace(Path(tmp_path / "traces" / f"{out['run_id']}.jsonl"))
    verifies = [n for n in parsed["nodes"] if n["name"] == "agent.verify"]
    assert [v["status"] for v in verifies] == ["failed", "skipped"]
    assert [v["attrs"]["attempt"] for v in verifies] == [1, 2]


def test_ask_verify_annotates_when_retry_still_fails(tmp_path, monkeypatch):
    fake = FakeChat(
        [
            {"thought": "先列作品", "action": {"tool": "list_works", "arguments": {"limit": 2}}},
            {"thought": "作答", "answer": "库里共有 1 个作品。"},
            {"thought": "再答", "answer": "库里共有 2 个作品。"},
        ]
    )
    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    out = ask("库里有哪些视频？", chat_fn=fake)

    assert "自动校验未通过" in out["answer"] and "在本轮工具结果里找不到出处" in out["answer"]
    assert out["verification"]["status"] == "failed"
    assert out["rounds"] == 3

    from pathlib import Path

    from vid_insights.pipeline.trace import parse_trace

    parsed = parse_trace(Path(tmp_path / "traces" / f"{out['run_id']}.jsonl"))
    verifies = [n for n in parsed["nodes"] if n["name"] == "agent.verify"]
    assert [v["status"] for v in verifies] == ["failed", "failed"]


def test_context_hard_limit_is_rechecked_after_tool_feedback(tmp_path, monkeypatch):
    """回归：agent.policy 只在进循环前查一次；工具反馈让 messages 变长后，每轮发送前要再查。"""
    from pathlib import Path

    from vid_insights.pipeline.trace import parse_trace

    q = "库里有哪些视频？各自互动数据怎么样？"
    monkeypatch.setenv("VID_INSIGHTS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    first = ask(q, chat_fn=FakeChat([{"thought": "直接答", "answer": "好了"}]))
    tr = parse_trace(Path(tmp_path / "traces" / f"{first['run_id']}.jsonl"))
    base = [n for n in tr["nodes"] if n["name"] == "agent.policy"][0]["attrs"]["context_bytes"]

    # 上限只比初始上下文多一点点：首轮能过，但工具反馈会让第二轮超限
    monkeypatch.setenv("VID_INSIGHTS_AGENT_CONTEXT_MAX_BYTES", str(base + 200))
    get_settings.cache_clear()
    fake = FakeChat(
        [
            {"thought": "先列作品", "action": {"tool": "list_works", "arguments": {"limit": 3}}},
            {"thought": "作答", "answer": "好了"},
        ]
    )
    out = ask(q, chat_fn=fake)

    assert len(fake.calls) == 1, "第二轮发送前应被上下文上限拦下，不再调模型"
    assert "上下文" in out["answer"] and "超过上限" in out["answer"]
    tr2 = parse_trace(Path(tmp_path / "traces" / f"{out['run_id']}.jsonl"))
    names = [n["name"] for n in tr2["nodes"]]
    assert "agent.context_stop" in names
    stop = [n for n in tr2["nodes"] if n["name"] == "agent.context_stop"][0]
    assert stop["status"] == "failed" and stop["attrs"]["context_bytes"] > stop["attrs"]["context_max_bytes"]


def test_tool_result_feedback_truncates_by_complete_rows():
    """回归：list 结果超预算时按完整行截断（不切半行 JSON），并告诉模型 shown/total。"""
    from vid_insights.pipeline.agent import _tool_result_feedback

    rows = [{"id": i, "content": "x" * 80} for i in range(30)]
    data = json.loads(_tool_result_feedback("search_comments", rows))
    assert data["truncated"] is True
    assert data["total_rows"] == 30 and data["shown_rows"] == len(data["result"]) < 30
    assert all(isinstance(r, dict) and set(r) == {"id", "content"} for r in data["result"])
    assert "截断" in data["note"] and "不是全集" in data["note"]
    # 预算内的小结果不截断
    small = json.loads(_tool_result_feedback("search_comments", rows[:1]))
    assert "truncated" not in small and small["result"] == rows[:1]
