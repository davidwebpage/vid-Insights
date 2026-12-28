# 架构说明（Vid Insights）

> 本文描述**当前实现**，与代码同步。数字类参数以 `src/vid_insights/settings.py` 与 `docs/CONFIG.md` 为准。

## 1. 分层

```
Web（零构建：index.html + app.js + trace.js + styles.css）
        │  fetch / SSE
API（FastAPI：api/main.py）
        │
Pipeline（采集 → 清洗 → 聚类/LLM → 引用核验 → 报告；Agent 多轮工具调用）
        │
Adapters（BilibiliAdapter / DouyinAdapter 插槽）
        │
DB（SQLAlchemy；SQLite 本地 / PostgreSQL 部署）+ 文件（data/traces、data/reports）
```

设计约束：
- **零构建前端**：静态文件直接由 API 进程托管，改前端无需重新打包。
- **原始响应可回溯**：`works.raw`、`comments.raw` 永久保留平台原始 JSON。
- **指标按天快照**：`work_metrics_snapshots` 不覆盖历史，形成时间序列。

## 2. 数据模型（核心资产）

| 表 | 作用 | 关键点 |
| --- | --- | --- |
| `works` | 一个平台作品一行 | `(platform, work_id)` 唯一 |
| `work_metrics_snapshots` | 每天一行指标快照 | `(work_fk, snap_date)` 唯一，含 `snap_time` |
| `comments` | 评论 + 楼中楼 | `parent_comment_id` 为空即主评论 |
| `danmaku` | 弹幕 | `offset_ms` 为视频内位置 |
| `ingest_coverages` | **每次采集的覆盖率快照** | 回答「这次采到全站多少」，可追溯到 `run_id` |
| `analysis_reports` | 报告 | 存 `themes/stats`，并记 `comments_at_generation / coverage / quality` |
| `agent_runs` | 执行账本索引 | Trace JSONL 与 Token 的索引 |
| `agent_memories` | 长期记忆 | 用户明确表达才写入 |

## 3. 一次「采集并分析」

1. `POST /api/ingest` → `ingest_bilibili()`：作品信息 → WBI 密钥 → 评论（游标分页）→ 楼中楼 → 弹幕 → 落库。
2. **覆盖率判定**（关键）：适配器记录 `fetched / server_total / capped / auth / stop_reason`；
   - 匿名被平台截断（每页 3 条、`is_end=True`）→ Trace 节点标红，报告与看板明确提示，不假装采完；
   - 登录态翻页至空页/上限 → 记 `partial` 或 `target_reached`；
   - **平台计数 ≠ 接口可枚举**：`all_count` 含被平台折叠/仅 App 可见/已过滤的评论；报告把 `platform_total / enumerable / unreachable` 分开披露，翻到空页且未 `capped` 时判定为「已取全接口可枚举的评论（有平台折叠差额）」；
   - 结果写入 `ingest_coverages`（含 `stop_reason`）。
3. `POST /api/report` → `generate_report()`：读取库内数据 + 最新快照 + 最新覆盖率 → 清洗去重/情感分类 → 主题（LLM 或规则）→ **引用核验** → 渲染 MD/HTML → 入库。
4. 报告携带「数据来源与口径」：采集方式、时间、一级/楼中楼/平台计数/接口可枚举/折叠差额、覆盖率、主题样本说明、引用核验通过率、局限。
   同时带「视频内容概览（简介 / 标签 / 章节 / 字幕摘要）」「传播表现（指标快照、互动率、相邻快照变化）」与「章节 × 弹幕热度」：报告不只讲评论区，也交代视频本身讲了什么、数据表现如何；视频侧信息只作背景，指标不代表因果，未取得字幕时明确写「仅覆盖简介 / 标签 / 章节」。
5. **报告可视化**（`pipeline/charts.py`，纯内联 SVG / HTML，零外部依赖、离线可用、可打印）：10 类图表——情绪环形图、覆盖率堆叠条、评论量按天柱状图、弹幕时间轴密度曲线（YouTube「Most Replayed」风格，峰值可跳播放器）、主题声量条形图（颜色=情绪）、讨论面正/中/负堆叠条、高频关键词、评论 vs 弹幕情感对比、高赞 TOP5 点赞条、引用核验统计。HTML 报告与独立「分析报告」页共用同一套数据与配色。
6. **看板与报告分离（drill-through）**：看板只放视频预览、指标 KPI、报告入口摘要与数据维度；完整报告移至独立 `#/report` 视图，保留打印/HTML 下载与返回入口。类似 Power BI 的 drill-through 同风格详情页，避免长报告挤占看板。

## 4. 报告扣紧（anti-hallucination）

- 主题中的每条引用必须是库内真实评论：先按 `comment_id` 精确匹配，再按正文前 24 字兜底匹配，否则剔除并计数；
- `citations_total / citations_verified / citations_dropped` 写入 `stats` 与 `quality`，报告正文与页面都展示；
- 样本口径显式披露：**LLM 模式把全部去重后评论分批送入模型**（每批 ≤ `BATCH_MAX=120` 条且 ≤ `BATCH_CHAR_BUDGET=9000` 字符；小样本一次调用，大样本携带已有主题目录逐批归并、代码按主题累计计数并去重总体结论）；规则模式用全部评论按反馈维度分桶。报告写明批次数、模型归类条数、失败批次数。

## 5. 每个作品只保留最新一份报告

- 新报告入库时替换同一作品的旧 `analysis_reports` 记录并清理旧 MD/HTML 文件，不存历史版本；报告页也不再展示历史报告切换列表；
- 每份报告记录 `comments_at_generation`；若之后评论数据增长但尚未重新生成，仍按「当前评论数 > 生成时评论数 × 1.1 + 5」判定 `is_stale`，提示「数据已过期」并提供「用最新数据重新生成」。

## 6. Agent 执行与治理

- 流程：意图识别 → 记忆召回 → Skill 路由/加载 → 工具装配 → 历史上下文 → **执行策略快照 `agent.policy`** → 多轮「思考 → 工具 → 反馈」→ **回答核验 `agent.verify`** → 交付；
- 治理：轮次上限、Token 预算、上下文字节硬上限（进循环前查一次，每轮发送前重查；首轮超限 `MODEL_CONTEXT_TOO_LARGE`，循环中超限 `agent.context_stop`）、单工具超时 + 合作式取消（`generate_report`）、限流类错误重试一次、取消信号检查、工具白名单（Skill）；
- 验证：`agent.verify` 对最终回答做确定性回检（数字 / 引文能否回溯到本轮工具结果）；不过退回模型改 1 次，仍不过则在回答里显式标注；
- 全部节点写入 Trace（`data/traces/<run_id>.jsonl`），前端 Trace Studio 可视化。

## 7. 可观测与存储

- Trace：每 run 一个 JSONL，节点含父子、耗时、Token、attrs；
- 报告：`data/reports/<run_id>.md|.html`；
- 保留策略：`vid-insights prune`（保留最近 N 份）。
