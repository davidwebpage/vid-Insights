# 离线评测与验收（Evaluation）

原则：**默认评测不花真钱**。合成数据与桩模型，不联网、不读取真实供应商凭据；真实模型评测单独一节，需明确知道会花 Token，且不能把合成结果当作线上链路验收。

## 1. 快速跑

```bash
# 单元测试（含报告口径、过期判断、引用核验、Agent 治理、回答核验）—— 80 项，不联网
.venv/bin/python -m pytest -q

# 离线冒烟：造数据 → 规则报告 → 校验覆盖率披露/质量指标 → Agent 策略节点
.venv/bin/python tests/smoke.py

# 非视频领域的最小 Agent 示例：6 个治理场景，零第三方依赖、不联网、不需要 API Key
python examples/mini_agent.py --demo

# 真实模型 golden set（会调用 .env 的 LLM、花真钱、耗时）：先看题再跑
.venv/bin/python examples/agent_eval.py --list
.venv/bin/python examples/agent_eval.py --case stats_bv
```

## 2. 覆盖的能力（断言清单）

| 类别 | 断言 |
| --- | --- |
| 数据覆盖率 | 报告披露 `server_total / fetched_total / coverage_ratio / auth` |
| 报告口径 | Markdown 含「数据来源与口径」「局限与说明」；HTML 含「讨论面分布」 |
| 报告入库 | `comments_at_generation / coverage / quality` 三列写入 |
| 引用核验 | 伪造引用被剔除、正文兜底匹配可恢复、统计计数正确 |
| 数据过期标记 | 数据增长后 `is_stale=True`，未增长时为 False（不保留历史报告） |
| Agent 治理 | Trace 含 `agent.policy`，记录上下文字节与预算；超限抛 `MODEL_CONTEXT_TOO_LARGE`；循环中每轮重查上限（`agent.context_stop`） |
| 回答核验 | 数字 / 引文可回溯才 `ok`；编造数字被退回改一次；仍不过则回答标注「自动校验未通过」；无证据 / 无数字时 `skipped` |
| 工具治理 | 工具超时抛 `TimeoutError` 并置位 `timeout_event`；限流错误仅重试一次；超时后的副作用工具本轮 `blocked` |
| 取消 | `cancel_event` 生效后 Trace 记 cancelled；`generate_report(cancel_event=已置位)` 不写文件、不写库 |

## 3. 真实模型评测（golden set）

- 题集：`examples/agent_golden.json`（12 条）——覆盖 5 个 Skill、闲聊不调工具、不存在的 BV、样本不足 / 单快照不能判趋势、显式记忆写入。
- 每条 `expect` 只断言**可判定的行为**：`skills_any` / `tools_any` / `tools_all` / `no_tools` / `answer_any` / `answer_regex_any|all` / `answer_min_chars` / `max_rounds` / `min_memories_saved`；以及默认的 `verify_not_failed`。
- 跑法：

```bash
.venv/bin/python examples/agent_eval.py --list                 # 不调模型
.venv/bin/python examples/agent_eval.py --case stats_bv         # 只跑一条
.venv/bin/python examples/agent_eval.py                        # 全套 → var/eval/agent_eval_<时间>.json
```

- **数据隔离**：默认把 SQLite 库复制到临时目录再跑（`--no-copy` 才在原数据目录跑）。评测会写 Trace / 报告 / 记忆，默认不污染生产库；`var/` 不进版本库。
- 输出：通过率、平均轮数、平均 tokens、校验未通过数、每条 case 的 checks 与答案全文（JSON）。
- 带数值的断言对应 2026-12-27 的数据快照（如 work 7 最新快照 play=209774、like=8611）；重采数据后要同步改。
- 这是「真模型答得对不对」；`tests/` 里注入假模型的单测是「机制对不对」。
- **不进默认 pytest / CI**（要花钱、要 key、慢）；`tests/test_agent_eval.py` 只离线校验题集 schema 与判分函数。
- 建议顺带做**消融**：同一套题分别关掉 Skill / 记忆 / 压缩，验证每个组件是否真的有用。
- 服务商 `ReadTimeout` 会让该 case 直接失败（`agent.think` 标 `ReadTimeout`，回答是「模型服务暂时不可用」——不是 Agent 逻辑失败）；看结果 JSON 的 `answer` / `error` 重新跑即可。
- **首次运行记录（2026-12-27）**：`audience_voice` 通过（4 轮）；随后被服务商连续 `ReadTimeout` 打断。同轮还暴露并修掉两个真问题：`list_works` 结果被 700 字硬切 → 模型连调 4 次 `list_works`（改为按完整行截断 + 预算 1200）；数字核验把 `BV1yESgzyEZj` 里的「1」当成数字（数字两侧加 ASCII 字母边界）。修后待服务恢复再重跑取基线。

## 4. 扩展到真实数据（可选）

在 `tests/smoke.py` 里把 `_seed` 换成真实库快照即可；建议另存一份 `var/eval/` 证据根（不提交）。若要评测真实模型质量：

1. 固定数据快照（评论/弹幕条数与 ID 清单）；
2. 固定模型与参数（写入 Trace 的 `agent.policy` / `llm.call`）；
3. 记录 Tokens 与耗时（`agent_runs.tokens_in/out`）；
4. 人工核对：主题是否覆盖主要观点、引用是否可回溯、结论是否越界。

## 5. 评测口径的边界

- 引用核验只保证「引用真实存在」，不保证「引用能代表主题」；
- Agent 的回答核验只查数字 / 引文能否回溯到本轮工具结果，不判断语义正确性；
- 覆盖率基于平台返回的 `all_count`，平台隐藏/折叠的评论无法统计；
- 情感为词表打分，仅供趋势参考，不等于精细情感判定。
