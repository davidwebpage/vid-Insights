# Agent 设计导读（从 Vid Insights 学习 Agent 内核）

> 面向想把 Agent 设计学明白的读者，而不是只想跑通产品的用户。
> 先跑 `examples/mini_agent.py`（个人记账领域、零依赖、离线）找直觉，再按下面 8 个模块对照真实代码 `src/vid_insights/pipeline/agent.py`。
> 行号对应 2026-12-27 的代码快照；偏移了就用函数名 / Trace 节点名搜（节点名是稳定的）。

## 0. 一分钟上手

```bash
python examples/mini_agent.py --demo                  # 离线演示：6 个场景，不需要 key
.venv/bin/python -m pytest tests/test_agent.py -q     # 假模型单测：循环 / 治理 / 核验
.venv/bin/python examples/agent_eval.py --list        # 真实模型 golden set（12 条）
.venv/bin/python examples/agent_eval.py               # 跑全套：花真钱、耗时（默认在数据副本上）
```

mini_agent 的 6 个场景与真实测试一一对应：循环 + Skill 路由、白名单、长期记忆、压缩 + 预算兜底、历史折叠、重复调用检测。改完示例跑 `pytest tests/test_mini_agent.py -q`。

## 1. 全局地图

```
用户提问
  ├─ ① agent.intent       规则预处理：BV 号 / 限定作品 / 关键词（零 Token）
  ├─ ② memory.recall      召回长期记忆（只读）
  ├─ ③ skill.route → skill.load   规则打分；命中则方法论进提示词、工具白名单收窄
  ├─ ④ agent.load_tools → agent.load_history → agent.policy（策略快照 + 首轮字节上限）
  └─ while True
       ├─ 每轮先重算 context_bytes：超限 → 折叠 → 仍超 → agent.context_stop 停止
       ├─ agent.think（第 N 轮，模型只输出一个 JSON：thought + action 或 answer）
       │    ├─ answer → agent.verify：数字 / 引文回检
       │    │    通过 → 结束；未通过 → 退回模型改一次；仍不过 → 回答里标注「未通过校验」
       │    └─ action → tool.<name>（白名单 / 超时 / 合作式取消 / 证据入账）→ 压缩? → 预算?
       └─ agent.budget_stop / agent.repeat_stop → 强制作答
  ├─ ⑤ memory.write       只认用户显式表达
  └─ ⑥ agent.answer        交付；Trace 落盘 + AgentRun 账本
```

> 确定性交给代码：意图、记忆抽取、Skill 路由、**回答核验**都不花 Token、可单测、Trace 留证据。模型只管需要判断的部分。

## 2. Loop

**做什么**：`ask()`（`agent.py:752`）就是一个 `while True`：模型每轮只做一件事——输出 JSON，要么 `action`（调一个工具），要么 `answer`（作答）。

| 内容 | 位置 |
| --- | --- |
| `MAX_ROUNDS=6` / `MAX_TOKENS_TOTAL=48000` / `THINK_MAX_TOKENS=500` / `FEEDBACK_MAX_CHARS=1200` | `agent.py:41-44` |
| JSON 解析 `_extract_json`（容忍 code fence / 前后杂字） | `agent.py:317-357` |
| 每轮 `agent.think` | `agent.py:1002-1040` |
| 解析失败重试：连续 2 次才中断 | `agent.py:1026-1038` |
| 决定作答 → 回答核验 → 退回 / 标注 | `agent.py:1041-1066` |
| 重复调用检测 `agent.repeat_stop`（同工具同参连续 3 次） | `agent.py:1078-1092` |
| 预算耗尽 → `agent.budget_stop` → 强制作答 | `agent.py:1183-1194` |
| 诚实兜底 `_fallback_answer` | `agent.py:594` |

**设计取舍**
- 出口是收敛的：模型给出 answer；或内核收场（预算耗尽 / 连续解析失败 / 上下文超限 / 模型不可用 / 取消）。没有「悄悄继续」。
- 预算耗尽不是抛错，而是再给一次「强制作答」机会；它还想调工具就 `_fallback_answer` 兜底，不编造数字。
- **回答核验（验证层）**：`verify_answer()`（`agent.py:537`）对最终 answer 做确定性检查——数字能不能在本轮工具结果里找到（或由它们算出：和 / 差 / 占比等），引号里的原话是否真在结果里。失败 → 退回模型改一次（`VERIFY_MAX_RETRIES=1`，`agent.py:445`）；再失败 → `_annotate_unverified()`（`agent.py:589`）在回答里显式标注。每次核验都是 `agent.verify` 节点（`agent.py:1054`）。
- 解析失败、核验失败都占一轮；轮次不够时不硬改，直接带标注交付。

## 3. Tool

**做什么**：工具是普通 Python 函数，返回 dict / list；注册表给模型看「名字 + 描述 + 参数说明」，执行层负责白名单、超时、重试与截断。

| 内容 | 位置 |
| --- | --- |
| 7 个业务工具 `tool_list_works` … `tool_generate_report` | `agent.py:72-207` |
| 注册表 `TOOLS` / `TOOL_MAP`（`generate_report` 带 `side_effect: True`） | `agent.py:209-262` |
| 工具清单写进提示词 `_tools_prompt` | `agent.py:265` |
| 结果回传 `_tool_result_feedback`（超 1200 字按**完整行**截断 + `shown_rows/total_rows`、`truncated` 提示） | `agent.py:368-408` |
| 线程超时 `_run_with_timeout` | `agent.py:411-443` |
| 执行治理（白名单 / 取消 / 超时 / 限流重试一次 / 证据入账） | `agent.py:1094-1161` |

**超时治理的两条补丁**
- **合作式取消**：Python 线程杀不掉，超时只是「不再等待」。`_run_with_timeout` 超时时置位 `timeout_event`；签名里有 `cancel_event` 的工具（`generate_report`）会在下一个检查点自行退出，不会「报了失败还在写库」。
- **超时后不再重复副作用工具**：`timed_out_tools` 记录；本轮再调同一副作用工具直接 `blocked`（`agent.py:1110`），不重复写库。

**其他取舍**
- 截断语义：先整体序列化、再截断结果值、补 `truncated` 与「不是全集」提示，模型读到的永远是合法 JSON。
- 异常分类决定回传措辞：`TypeError` 回传正确参数格式；业务 `ValueError` 回传原因；未知 / 越权工具用不同 error code。
- 工具函数不感知 LLM：可单测、可 API / 脚本直调。
- 只读工具超时后在后台跑完也无害；副作用工具才需要合作式取消。

## 4. Skill

**做什么**：Skill 是「一类问题的处理套路」：Markdown 正文是方法论，front matter 带触发词和工具白名单。命中后原文进提示词，并收窄可用工具。

| 内容 | 位置 |
| --- | --- |
| front matter 解析与注册表 | `pipeline/skills/__init__.py:48-103` |
| 打分与路由 `score_skill` / `route_skills` / `select_skills` | `pipeline/skills/__init__.py:116-140` |
| 5 个方法论 Markdown | `pipeline/skills/*.md` |
| 路由 / 读取节点 | `agent.py:869-898` |
| 白名单合并 `_merge_tool_whitelist` | `agent.py:295-312` |
| 越权拒绝 | `agent.py:1104-1109` |

**取舍**：规则路由而不是让模型选 Skill——零 Token、可解释（Trace 里能看到每个候选的得分与命中词）、可单测。
**新增 Skill**：放一个 `.md`，写 `name / title / description / triggers / tools / version` + 正文；不改代码。

## 5. Context

**做什么**：发给模型的消息分层拼出来：系统提示词（角色 + 工具清单 + Skill 方法论 + 长期记忆）+ 整理过的历史 + 当前提问 + 本轮往返。

| 内容 | 位置 |
| --- | --- |
| 系统提示词 `build_system_prompt` | `agent.py:269-293` |
| 历史整理 `build_history_context`（6000 字预算，超了折叠最早的来回） | `agent.py:633-725` |
| 本轮压缩 `_compress_history`（保留最近 4 条 = 2 轮） | `agent.py:726-750` |
| 常量：历史预算 6000 / 单条 4000 / `KEEP_RECENT=4` | `agent.py:50-54`、`agent.py:314` |
| 首轮策略快照 `agent.policy` + 字节硬上限 | `agent.py:944-972` |
| **每轮重算字节数 → 折叠 → 仍超 `agent.context_stop`** | `agent.py:979-998` |
| 本轮压缩 `agent.compress` | `agent.py:1165-1182` |

两种「压缩」不要混：

| | 历史上下文（跨提问） | 本轮上下文（提问内） |
| --- | --- | --- |
| 对象 | 之前的 user / assistant 消息 | 本次提问内的 thought / tool feedback 往返 |
| 触发 | 总字符 > 6000 | 往返 ≥ 3 轮；或上下文将超字节上限 |
| 策略 | 最早的来回折叠成摘要，较新保留原文 | 折叠较早往返，最近 2 轮原文 |
| Trace | `agent.load_history` | `agent.compress` |

**硬上限**：`agent_context_max_bytes`（默认 256KB）超限直接拒绝，不偷偷截断证据；**进循环前查一次，每轮发送前还会再查**（工具反馈会让 messages 继续增长）。首轮超 → `MODEL_CONTEXT_TOO_LARGE` 异常；循环中超 → 先折叠，仍超 → `agent.context_stop` 后兜底回答。`agent.think` 的 attrs 记了当轮的 `context_bytes`。

## 6. Memory

**做什么**：跨会话记住用户显式表达的偏好 / 身份 / 关注对象；召回后注入系统提示词；可查看、可删除。

| 内容 | 位置 |
| --- | --- |
| 规则抽取 `extract`（三组正则） | `pipeline/memory.py:34-50` |
| 写入去重 `save`（上限 100，淘汰最旧） | `pipeline/memory.py:53-76` |
| 召回打分 `recall`（词面重叠，取 6 条） | `pipeline/memory.py:79-101` |
| 查看 / 忘记 | `pipeline/memory.py:104-126` |
| `memory.recall` / `memory.write` 节点 | `agent.py:858`、`agent.py:1201` |
| API `/api/memories`、`/api/skills` | `api/main.py` |

**取舍**：宁可不记，不偷偷记；记忆只是提示词参考，冲突时以工具返回为准；词面召回对「几条到几十条偏好」够用，也是将来换语义记忆的接口。

## 7. Trace

**做什么**：每个阶段、每次模型调用、每次工具调用都是节点，带父子、状态、耗时、Token、attrs；落盘 `data/traces/<run_id>.jsonl`；前端 Trace Studio 还原执行树。

| 内容 | 位置 |
| --- | --- |
| `TraceRecorder` / `parse_trace` | `pipeline/trace.py` |
| Agent 内 begin / end / notify 埋点 | `agent.py:785-826` |
| 查询接口 `/api/trace/{run_id}` | `api/main.py` |
| 执行账本 `AgentRun` | `models.py:111` |

**节点链**：`agent.intent` → `memory.recall` → `skill.route` → `skill.load` → `agent.load_tools` → `agent.load_history` → `agent.policy` → (`agent.think` → `tool.<name>` → `agent.compress`? …)* → `agent.verify`(×核验次数) → `agent.context_stop`? / `agent.repeat_stop`? / `agent.budget_stop`? → `memory.write` → `agent.answer`。

**取舍**：Trace 是结构化执行证据，不是日志——评测直接断言「某节点存在且 attrs 正确」。

## 8. Governance

| 边界 | 实现 | Trace 证据 |
| --- | --- | --- |
| 用哪些工具 | Skill 白名单并集；越权 denied | `agent.load_tools`、`tool.<name>` `tool_not_allowed` |
| 多少轮 / 多少 Token | `max_rounds=6`、`max_tokens_total=48000`；超限强制作答 | `agent.budget_stop` |
| 上下文多大 | 字节硬上限，进循环前 + 每轮发送前各查一次 | `agent.policy` / `agent.context_stop` / `MODEL_CONTEXT_TOO_LARGE` |
| 单次工具多久 | 独立线程超时；超时置位 `timeout_event`（合作式取消）；副作用工具本轮不再重试 | `tool.<name>` 的 `error=TimeoutError`、`agent.load_tools` |
| 回传多少工具结果 | 1200 字上限，按完整行截断标 `truncated=true` + `shown_rows/total_rows` | `tool.<name>` 的 `feedback_truncated` |
| 能否中途停止 | `ask_stream` + `cancel_event` + `/api/agent/cancel/{run_id}` | `agent.think` 的 `error=cancelled` |
| 写什么长期记忆 | 仅显式表达 | `memory.write` 的 `extracted` / `saved` |
| **回答可信吗** | `agent.verify` 数字 / 引文回检；不过退回改 1 次；仍不过标注 | `agent.verify` 的 `status` / `issues` / `numbers_unmatched` / `quotes_unmatched` |
| 最终交付 | 预算耗尽 `_fallback_answer` | `agent.answer` 的 `verify_status` |

**去哪看**：`docs/GOVERNANCE.md`（决策所有权、预算、字段、已知限制）；测试 `tests/test_agent.py`、`tests/test_governance.py`。

## 9. 评测：golden set（真实模型）

- `examples/agent_golden.json`：12 条固定问题（覆盖 5 个 Skill + 闲聊 + 缺数据 + 记忆）；每条 `expect` 只断言**可判定的行为**：`skills_any` / `tools_any` / `answer_regex_*` / `max_rounds` / `no_tools` / `verify_not_failed`。
- 跑法：`examples/agent_eval.py --list` → `… --case stats_bv` → `…`（全套，真实模型，花真钱）。
- 默认把 SQLite 库**复制到临时目录**再跑（不写生产库 / Trace / 记忆）；`--no-copy` 才在原目录跑。结果 JSON 写 `var/eval/agent_eval_<时间>.json`（不进版本库）。
- 输出：通过率、平均轮数、平均 tokens、校验未通过数。这是「真模型答得对不对」；`tests/` 里的 80 项假模型单测是「机制对不对」。
- 顺带做**消融**：同一套题分别关掉 Skill / 记忆 / 压缩跑，验证组件是否真的有用。

## 10. 模块 ↔ 文件对照

| 模块 | 真实实现 | mini_agent 对应 | 关键测试 |
| --- | --- | --- | --- |
| Loop | `pipeline/agent.py` `ask()` | `ask()` | `tests/test_agent.py` |
| Tool | `agent.py` `tool_*` / `TOOLS` / `_tool_result_feedback` / `_run_with_timeout` | 同名函数 | `test_tool_result_feedback_truncation_stays_valid_json`、`test_tool_timeout_raises` |
| Skill | `pipeline/skills/__init__.py` + 5 个 `.md` | `SKILL_TEXTS` / `route_skills` | `test_skill_routing_picks_methodology_by_question` |
| Context | `build_system_prompt` / `build_history_context` / `_compress_history` | 同名函数 | `test_history_*`、`test_context_compression_*` |
| Memory | `pipeline/memory.py` | `memory_extract/save/recall` | `test_memory_write_then_recall_across_sessions` |
| Verify | `verify_answer` / `agent.verify` | — | `test_verify_answer_*`、`test_ask_verify_*` |
| Trace | `pipeline/trace.py` + `web/trace.js` | `TraceRecorder` | `tests/test_trace.py` |
| Governance | 预算 / 白名单 / 超时 + `docs/GOVERNANCE.md` | — | `tests/test_governance.py` |
| Eval | `examples/agent_eval.py` + `agent_golden.json` | — | `tests/test_agent_eval.py` |

> `tests/test_agent.py` 全部通过 `chat_fn` 注入脚本化假模型：**不联网、不花钱、结果确定**。真实模型只在线上和 golden set 里调用。

## 11. 五个取舍 + 练习

1. **确定性优先**：意图、记忆抽取、Skill 路由、回答核验都是规则，零 Token、可解释、可单测。
2. **预算与边界写成代码并留证据**：每个边界都有 Trace 节点与 attrs，测试直接断言它们。
3. **工具结果截断也要诚实**：合法 JSON + `truncated=true` + 提示「不是全集」。
4. **Skill = 方法论 + 工具白名单**：越权被拒并回传原因，会话继续。
5. **Trace 优先于日志**：节点树 + attrs + Token + 耗时，可回放、可断言。

**动手练习**：① 在 mini_agent 里加第 3 个 Skill（只改 `SKILL_TEXTS`）；② 给某个工具加一个 `retriable=True` 异常，在 `tests/test_agent.py` 写只重试一次的测试；③ 在 `agent_golden.json` 加一条你关心的真实问题并跑 `--case`；④ 读 `docs/GOVERNANCE.md` 的已知限制，挑一条设计改进方案。
