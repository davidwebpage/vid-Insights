# Agent 治理（Governance）

本文说明 Agent 执行中「谁决定、边界在哪、怎么观测」，与 `docs/ARCHITECTURE.md` 第 6 节配套。

## 1. 决策所有权

| 决策 | 所有者 | 说明 |
| --- | --- | --- |
| 用哪个 Skill / 哪些工具 | 规则路由（`skill.route`）+ 白名单 | 模型不能自行扩大工具集 |
| 是否继续循环 | 内核（`agent.think` 循环） | 受轮次、Token、上下文大小约束 |
| 停止 / 取消 | 客户端 `cancel_event` | 模型调用返回后立即生效，工具执行前再检查一次 |
| 回答是否可信 | `agent.verify` 确定性核验（数字 / 引文） | 不过退回模型改 1 次；仍不过则在回答里显式标注「自动校验未通过」 |
| 最终交付 | `agent.answer` | 预算耗尽时用 `_fallback_answer` 诚实兜底 |

## 2. 预算与硬边界（写入 `agent.policy` 节点）

- `max_rounds`：最多几轮「思考 → 工具」；
- `max_tokens_total`：单次提问入+出总预算；
- `context_max_bytes`：发给模型的上下文 UTF-8 字节上限。**超限直接拒绝**（`MODEL_CONTEXT_TOO_LARGE`），绝不截断证据字段去「凑大小」；进循环前测一次，**每轮发送前还会重新测量**（工具反馈会让 messages 继续增长）：先折叠较早往返，仍超则 `agent.context_stop` 停止并兜底；
- `tool_timeout_s`：单次工具超时，超时按失败处理并记录；超时的同时置位 `timeout_event`（合作式取消），并让副作用工具本轮不再重复执行；
- `feedback_max_chars`：工具结果回传模型的截断长度，截断时显式标记 `truncated=true` 并提示「不是全集」；
- **回答核验**（`agent.verify`）：确定性检查数字 / 引文能不能回溯到本轮工具结果；`VERIFY_MAX_RETRIES=1`，最多退回模型改一次。

> `agent.policy` 在进循环前落一次快照，记录当时的全部生效值 + 实际上下文字节数；之后每轮 `agent.think` 的 attrs 还记录当轮 `context_bytes`。

## 3. 工具执行

1. 白名单校验：`tool_name ∈ allowed_names`，否则拒绝（`denied`）；
2. 取消检查：执行前若已收到取消信号则中止；
3. 超时保护：工具在独立线程执行，超过 `tool_timeout_s` 抛 `TimeoutError`；
   - Python 线程杀不掉，超时只是「不再等待」；`_run_with_timeout` 同时置位 `timeout_event`；
   - 签名里带 `cancel_event` 的工具（`generate_report`）会在下一个检查点自行退出，避免「告诉你失败、后台却继续写库」；
   - **副作用工具超时后，本轮不再重复调用**（`blocked`，`timed_out_tools`）；
4. 重试：仅对**可重试**错误（如限流 `retriable=True`）重试一次，退避 2s；
5. 记录：`tool.<name>` 节点含 `result_rows / result_chars / feedback_truncated / attempts`；成功的完整结果进 `tool_evidence` 供回答核验。

## 4. 上下文与记忆

- 历史：`build_history_context()` 按字符预算保留全部来回，超出把最早往返折叠为摘要（保留最近原文）；
- 记忆：仅「用户明确表达」才写入（正则触发），召回按词面相关打分，条数上限 100、单次召回 6；
- 会话：前端 `localStorage` 保存会话；后端无持久 Run 状态机（**已知限制**，见下）。

## 5. Trace 字段（对齐「能解释每一步」）

| 节点 | 关键 attrs |
| --- | --- |
| `agent.intent` | question、matched_bv、keywords、history_turns |
| `memory.recall` / `memory.write` | 命中 / 写入条数 |
| `skill.route` / `skill.load` | 打分、命中 Skill、工具白名单 |
| `agent.load_tools` | 工具数、提示词字符 |
| `agent.load_history` | 来回数、折叠数、字符 / token 估算 |
| `agent.policy` | **模型 / 轮次 / Token / 超时 / 上下文字节 / 工具白名单** |
| `agent.think` | round、rounds_left、tokens_left、forced、context_bytes |
| `tool.<name>` | arguments、result_rows、result_chars、truncated、attempts |
| `agent.verify` | attempt、status、numbers_checked / numbers_unmatched、quotes_checked / quotes_unmatched、issues、source_mentioned |
| `agent.compress` | 折叠消息数、节省字符 |
| `agent.context_stop` | context_bytes、context_max_bytes、error=MODEL_CONTEXT_TOO_LARGE |
| `agent.answer` | 工具调用、轮次、tokens_used、verify_status |

## 6. 已知限制（诚实清单）

- **无服务端 Run 持久化**：刷新 / 重启后不能恢复在途任务，仅 Trace 留痕；
- **取消是软取消**：无法中断已在途的 HTTP 请求（模型 / 工具返回后才生效）；
- **超时不能强杀线程**：只有接收 `cancel_event` 的工具（`generate_report`）会在检查点退出；只读工具后台跑完无害；
- **回答核验只查「可回溯」**：数字 / 引文能否在本轮工具结果里找到；不判断语义是否正确、引用是否代表主题；
- **无结构化澄清**：缺视频 / 缺时间范围时靠模型自行追问，未做 `ask_clarification` 挂起续接；
- **无多用户 / 鉴权**：默认单用户本地部署，接口未做鉴权（部署到公网前必须补）；
- **无视频画面 / 语音理解**：只分析评论文本、弹幕与指标。

以上限制按优先级在 `README` 路线图中列出。
