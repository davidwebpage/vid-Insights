# Vid Insights · 视频洞察 Agent

**一句话**：输入一个 B 站视频链接，Agent 自动采集信息、评论、弹幕，落库后生成**每条结论都能回溯到原文字句**的观众洞察报告，全程 Trace 可追踪，并提供网页看板和 API。

> 定位：一个懂视频数据的 AI Agent——双链路数据接入（B 站公开接口 + 抖音官方授权）+ 统一数据模型 + 十维深度洞察 + 可回溯引用的报告。
> 抖音官方授权链路在路线图 M1（需要扫码授权）；当前已跑通 B 站全链路。

**同时也是给 Agent 学习者的参考实现**：它不只是一个 Agent 应用——`Loop / Tool / Skill / Context / Memory / Verify / Trace / Governance` 八个主干都在真实业务里落地，且有单测与 Trace 证据。想学设计而不是只想跑产品，直接从 **[docs/AGENT-DESIGN.md](docs/AGENT-DESIGN.md)** 开始：

- 🧭 **[Agent 设计导读](docs/AGENT-DESIGN.md)**：按模块讲清「做什么 → 去哪看（文件:行号）→ 最小实验 → 设计取舍」；
- 🧪 **[examples/mini_agent.py](examples/mini_agent.py)**：同一套内核换成「个人记账」领域的最小示例（约 1000 行、零第三方依赖、不联网、不需要 API Key），`python examples/mini_agent.py --demo` 直接看 6 个治理场景的 Trace；
- 🎯 **[真实模型 golden set](examples/agent_eval.py)**：`examples/agent_golden.json` 12 条固定问题，`examples/agent_eval.py --list` 看题、直接跑测「真模型答得对不对」（默认在数据副本上跑，不写生产库）；
- 📄 许可证：[MIT](LICENSE)。

---

## 一、最终形态（部署架构）

```
┌─────────────────────────┐         ┌──────────────────────────────┐
│  前端：网页看板            │  HTTP   │  后端：FastAPI 服务            │
│  （纯静态 HTML，零构建）    │ ──────► │  采集 · 数据库 · 分析 · API    │
│  可部署到 Cloudflare Pages │  JSON   │  部署到任意常驻平台             │
└─────────────────────────┘         └──────────────────────────────┘
```

- **前端**在 `src/vid_insights/web/`（`index.html` + `styles.css` + `app.js` + `trace.js`，零依赖、零构建），整个目录直接扔到 Cloudflare Pages 即可。点左下角"后端已连接"可以填后端地址跨域访问（后端已开 CORS）。
- **后端**必须单独部署（采集和数据库不可能跑在静态页面里）。带 `Dockerfile` 和 `docker-compose.yml`（含 PostgreSQL），任何能跑 Docker 的平台（Railway / Fly.io / 轻量云服务器）都可以。

本机开发时两者都在 `127.0.0.1:8000`，一个命令全起来。

---

## 二、完整架构

```mermaid
flowchart TB
    subgraph 应用层
        WEB["网页看板<br/>采集/报告/Trace"]
        CLI["命令行<br/>vid-insights ingest/report/serve"]
    end
    subgraph API层
        API["FastAPI<br/>/api/ingest · /api/report · /api/works · /api/trace"]
    end
    subgraph 分析流水线
        CLEAN["清洗去重<br/>同人刷屏合并记声量"]
        SENT["情感分类<br/>词表打分(可解释)"]
        THEME["主题归纳<br/>LLM优先/规则兜底"]
        VERIFY["引用核验<br/>结论必须对应真实评论"]
        REPORT["报告渲染<br/>MD + HTML 落盘"]
    end
    subgraph 采集流水线
        ADAPT["平台适配层<br/>BilibiliAdapter(WBI签名)"]
        INGEST["采集入库<br/>upsert + 当日指标快照"]
    end
    subgraph 数据层
        DB[("SQLite(本地)/PostgreSQL(部署)<br/>统一schema · raw留档")]
        FILES[("data/reports<br/>data/traces")]
    end
    WEB & CLI --> API
    API --> INGEST
    INGEST --> ADAPT
    INGEST --> DB
    API --> CLEAN --> SENT --> THEME --> VERIFY --> REPORT
    REPORT --> DB & FILES
    THEME -.LLM API.-> LLM["OpenAI兼容接口<br/>(DeepSeek等,可选)"]
```

**分层职责（每层一句话）**：

| 层 | 职责 |
| --- | --- |
| 平台适配层 | 只负责"从平台拉数据并翻译成统一格式"。每个平台一个适配器，声明自己的能力边界；风控/签名/限速都关在这里 |
| 采集流水线 | 拉取 → upsert 入库 → 记当日指标快照；一次采集是一次可追踪的 run |
| 分析流水线 | 清洗 → 情感 → 主题 → **引用核验**（报告里每条引用都必须能对应到库内真实评论，核验不过就剔除）→ 渲染 |
| API 层 | 把上面两层暴露成 HTTP 接口，前后端分离 |
| 数据层 | 统一 schema；`raw` 字段永远保留平台原始响应，可回溯；指标按天快照成时间序列 |

---

## 三、一次"采集并分析"发生了什么（数据流）

1. 你在看板输入 `BV1GJ411x7h7` 点"采集并分析"；
2. 后端 `BilibiliAdapter` 调 B 站公开接口：作品信息 →（WBI 签名后）按热度翻页拉评论 → 按 cid 拉弹幕 XML，每次请求间隔 1.2 秒限速；
3. 数据翻译成统一模型落库：作品 1 行、**当天指标快照** 1 行（播放/点赞按天成时间序列，绝不覆盖历史）、评论逐条 upsert、弹幕全量替换；
4. 分析流水线从库里读数：同人刷屏的评论合并成一条并记"声量"；词表打正/负分；按反馈维度分桶归纳主题（配了 LLM key 时由 LLM 归纳，主题下挂代表评论）；
5. **引用核验**：主题里每条引用评论的 ID 必须真实存在于库内，否则剔除——报告不会引用不存在的原话；
6. 生成 Markdown + HTML 报告落盘，正面/负面占比超 30% 触发预警；
7. 整个过程每个节点的耗时、状态、Token 消耗写入 `data/traces/{run_id}.jsonl`，看板直接渲染执行树。

---

## 四、目录地图

项目根目录只保留 `vid_insights/`（应用主体）与双击启动/停止的 `.command` 快捷方式：

```
.
├─ 启动VidInsights.command / 停止VidInsights.command   # macOS 双击启动/停止（调用 vid_insights/start.sh|stop.sh）
└─ vid_insights/
   ├─ src/vid_insights/
   │  ├─ adapters/          # 平台适配层：base.py / bilibili.py（WBI 签名+限速）/ bili_login.py（扫码登录）/ douyin_official.py
   │  ├─ pipeline/          # 采集与分析流水线
   │  │  ├─ ingest.py       #   采集→覆盖率诊断→落库
   │  │  ├─ clean.py / sentiment.py / cluster.py / insights.py
   │  │  ├─ llm.py          #   LLM 全量分批主题归纳（OpenAI 兼容，可选）
   │  │  ├─ report.py       #   报告流水线 + 引用核验 + MD/HTML 渲染
   │  │  ├─ charts.py       #   10 类内联 SVG/HTML 图表（零外部依赖）
   │  │  ├─ agent.py        #   Agent 多轮工具循环 + 治理预算 + SSE
   │  │  ├─ skills/         #   Skill 注册表：*.md 方法论 + 触发词 + 工具白名单
   │  │  ├─ memory.py       #   长期记忆：显式偏好抽取与召回
   │  │  └─ trace.py        #   Trace JSONL（节点树/耗时/Token/attrs）
   │  ├─ models.py          # 统一数据模型（8 张表，见下节）
   │  ├─ api/main.py        # FastAPI 全部接口
   │  ├─ web/               # 零构建前端：index.html / styles.css / app.js / trace.js
   │  ├─ cli.py             # 命令行：ingest / report / ask / serve / runs / doctor / prune
   │  └─ db.py / settings.py
   ├─ tests/                # 80 项单测 + tests/smoke.py 离线冒烟（无网络、无真实模型）
   ├─ examples/             # mini_agent.py：换领域的最小 Agent 示例（个人记账，零依赖）
   ├─ docs/                 # AGENT-DESIGN 学习导读 + 架构/配置/治理/运维/评测文档 + screenshots/
   ├─ LICENSE               # MIT
   ├─ .github/workflows/ci.yml
   ├─ start.sh / stop.sh    # 启动/停止脚本
   ├─ Dockerfile / docker-compose.yml
   └─ .env.example          # 配置模板
```

## 五、数据模型（核心资产）

| 表 | 作用 | 关键设计 |
| --- | --- | --- |
| `works` | 作品 | `(platform, work_id)` 唯一；`raw` 保留平台原始响应 |
| `work_metrics_snapshots` | 指标快照 | `(作品, 日期)` 唯一，播放/点赞是**时间序列**；`snap_time` 记录每次采集时刻（前端显示精确到分钟） |
| `comments` | 评论（支持楼中楼） | `(platform, comment_id)` 唯一，跨 run 增量 upsert |
| `danmaku` | 弹幕 | `offset_ms` 记录在视频中的位置 |
| `agent_runs` | 执行记录 | Trace JSONL 的索引，Token 消耗账本 |
| `analysis_reports` | 分析报告 | 主题与统计存 JSON，md/html 落盘 |

## 六、快速开始（双击即用）

**macOS**：双击 `启动VidInsights.command`（工作区根目录或 `vid_insights/` 里都有）——自动准备环境 → 后台启动服务 → 自动打开浏览器。停止：双击 `停止VidInsights.command`。

**终端方式**：

```bash
cd vid_insights && ./start.sh     # 等价于双击；停止用 ./stop.sh
```

服务后台常驻（日志在 `data/serve.log`），关掉终端窗口不影响运行。

看板效果（真实运行截图，见 `docs/screenshots/`）。页面共四个侧栏视图 + 一个下钻报告页，遵循「看板只放摘要与入口，完整报告独立成页」的设计：**分析面板**（输入链接 → 视频预览 + 指标 KPI + 报告入口 + 数据维度（评论/弹幕/播放数据，均为限高滚动列表） + 底部常驻 AI 对话框）、**洞察记录**（每个视频一行，「分析报告」按钮下钻到报告页）、**细节对话**（Agent 流式步骤与回答 + 长期记忆）、**Trace 追踪**；从分析面板点「查看完整报告」进入**分析报告**下钻页（数据口径、视频概览、传播表现、情绪/主题/时间轴可视化、深度洞察（文本与讨论）、原话引用、打印/导出 PDF）。深度洞察不再占用分析面板页签。顶栏面包屑 `分析面板 / BV号 标题 / 分析报告` 支持逐级点击返回：

| 分析面板（简洁摘要 + 报告入口） | 独立分析报告页 |
| --- | --- |
| ![分析面板](docs/screenshots/dashboard.png) | ![分析报告](docs/screenshots/report-page.png) |

| 报告可视化（时间轴 / 关键词 / 情感对比） | 洞察记录 |
| --- | --- |
| ![报告可视化](docs/screenshots/report-charts.png) | ![洞察记录](docs/screenshots/works.png) |

Trace 追踪（Trace Studio）——每次执行都能还原成执行图、时间线与节点详情：

| 浅色 | 深色 |
| --- | --- |
| ![Trace Studio 浅色](docs/screenshots/trace-studio-light.png) | ![Trace Studio 深色](docs/screenshots/trace-studio-dark.png) |

Agent 会话（细节对话）的 Trace —— 多轮「模型思考 ↔ 工具调用」，节点数由真实轮次决定：

![Agent 会话 Trace](docs/screenshots/trace-agent.png)

Trace Studio 的用法：

- 顶部选一次执行（或输入 `run_id` 查询、导入本地 `data/traces/*.jsonl`），右侧是本次运行的耗时 / Token / 节点数；
- **执行图**：节点卡片按「执行顺序」排布，或切「父子关系」看调用树；点节点选中，卡片可横向翻页、缩放、适应画布；
- **执行时间线**：按节点实际起止时间画跨度条，颜色对应节点类型；
- **节点详情**：耗时、占运行耗时比例、开始偏移、Token 分布、节点属性（采集条数 / 模型 / 写入表等）、父子跳转与原始 JSON；
- 「原始节点」是表格视图，方便逐行核对。

记录的节点链（与真实执行步骤一一对应，缺口都已补齐）：

- **采集 run**：作品信息 → WBI 密钥 → 一级评论 → 楼中楼回复 ∥ 弹幕 → 落库 → 运行结束；每个采集节点带 HTTP 请求数与限速等待；
- **报告 run**：加载数据 → 清洗去重 → 主题归纳（LLM 时展开为 构建提示词 → 调用模型 → 解析返回；失败自动降级规则版并在图上标红）→ 引用核验 → 报告渲染 → 报告落库。
- **Agent run**：意图识别 → 召回长期记忆 → 路由 Skill → 读取 Skill（命中的方法论原文进提示词；没命中记一个 skipped 节点）→ 读取工具集（按 Skill 白名单收窄）→ 载入历史上下文（全部来回按预算整理，超出部分折叠成摘要）→（模型思考·第N轮 → 工具·xxx → 上下文压缩?）×N → 回答核验 `agent.verify`（数字 / 引文回检：不过退回改 1 次，仍不过标注）→ 提取长期记忆 → 结果交付；每轮发送前重查上下文硬上限（超限先折叠，仍超 `agent.context_stop`）；轮次/Token 预算耗尽会出现「预算中止」，模型服务不可用、工具报错、白名单拒绝、客户端取消都会如实标红/标灰并自动恢复。节点类型新增 `skill`（青色）与 `memory`（品红）两种。

### 上下文策略（历史对话怎么带给模型）

| 场景 | 行为 |
| --- | --- |
| 同一会话第 N 次提问 | 前端把该会话**全部** user / assistant 轮次放进 `history`；API 原样透传，不截断条数 |
| 历史总字符 ≤ 6000 字（约 15 个中等长度的来回） | 全部原文带入，一条不丢 |
| 历史超出预算 | 最早的来回折叠为一段「历史对话摘要」（每个提问保留、回答保留开头 150 字要点，**不丢轮次**），最近的来回保持完整原文；摘要最多占预算 35%，过长则进一步压成一行提问 |
| 单条回答异常长（>4000 字） | 仅对该条保留开头并注明截断；正常回答（含 Markdown 表格）完整保留 |
| 防御性上限 | 最多回看 60 个来回；单会话最多保留 30 个会话在浏览器本地 |
| 可观测 | Trace 里 `agent.load_history` 节点记录：来回数、折叠数、保留原文数、带入字符、估算 Token、预算；Trace 页面有中文属性标签 |

> 与「本轮上下文压缩」的区别：历史上下文是**上次提问**留下的对话，按字符预算整理；上下文压缩是**本次提问内**多轮工具调用的往返（`tool_calls` 结果）折叠，超过 2 轮工具往返才触发，两者互不挤占预算。

### 分析面板 · 底部对话框与飞入过渡

- 底部对话框 `position` 于分析面板底部，左右占满内容区（不是浮在中间的卡片）；启动态与结果态是同一条，滚动报告时始终可见；
- 选中某个视频后对话框上方出现「正在针对《…》提问」上下文 chip，点 × 可清除改问整个数据库；发送时会带 `work_pk` 与标题一起进对话；
- 点击发送（或 Enter）：底部输入框**克隆一份并做形变飞行**（`transform: translate + scale` 从底部全宽矩形过渡到细节对话页输入框的位置与尺寸），同时路由切到 `#/agent`，侧栏 / 消息区淡入等待，飞行落地后输入框回弹一次，然后立刻开始流式回答；`prefers-reduced-motion` 下退化为直接切换。

### 细节对话 · 流式过程可视化

- 发送后立即在对话页出现一条**紧凑的实时状态条**（约 36px 高，不抢版面），通过 `POST /api/agent/stream`（SSE）**轮播当前进行到的步骤**：`第 N 步 · 意图识别 / 召回长期记忆 / 路由 Skill / 读取 Skill · … / 读取工具集 / 模型思考 · 第 k 轮（正在思考…）/ 工具 · xxx（调用中… → 已返回结果）/ 正在整理回答…`，配细进度光带与轮转图标；想提前看全部明细可点开状态条，里面是完整节点时间线（命中触发词、工具白名单、来源文件、每轮 thought 原话、耗时、Token、工具参数与结果预览）；
- 回答按 Markdown 渲染（标题 / 列表 / 表格 / 引用 / 代码块，先转义再解析，无 XSS 面），是消息的主体（14.5px / 1.78 行高）；**完成后执行过程自动收起为一行小字摘要**（如「执行过程 Skill 1 个 · 3 轮思考 · 2 次工具调用 · 9.4 s」），Skill 徽标、召回记忆数、Token 等细节收进展开区，点一下状态条即可展开回看，展开状态随会话持久化；运行期间手动展开的，完成后保持展开；
- 多轮追问：同一会话里每次提问把**全部历史轮次**（`history`）带给后端，由 `build_history_context` 按字符预算整理（见下）；不再按「最近 8 条」硬截断；
- 生成中显示红色停止按钮：调用 `POST /api/agent/cancel/{run_id}` 置位取消标志，当前模型调用返回后会话以 `cancelled` 状态收尾并如实记入 Trace（不会产生半截回答）；
- 失败（未配置 LLM / 网络断开 / 模型不可用）显示红色气泡与「重试」按钮，一键重发同一问题；对话与历史保存在浏览器 `localStorage`，刷新后恢复上次选中的会话（修复了旧版刷新后 `chatActiveId` 丢失导致「会话看起来没了」的问题）。

### 站点图标

`web/` 下自带一套 favicon（松绿渐变圆角方块 + 白色脉搏折线 + 暖金回声点，与侧栏 brand-mark 同源）：`favicon.svg`（矢量主图标）、`favicon.ico`（16/32/48 兜底）、`favicon-32/48/192/512.png`、`apple-touch-icon.png`（180×180 不透明底）。`index.html` 头部已全部声明并带 `?v=3` 版本号，浏览器硬刷新后即可看到。

### Skill 与长期记忆（Agent 治理补齐）

对齐 EchoFrame trace 中我们之前缺失的几步：

| 步骤 | 本项目的实现 | Trace 节点 |
| --- | --- | --- |
| **读取 Skill** | `pipeline/skills/*.md` 共 5 个方法论：`audience_voice` 观众声音分析、`compare_works` 多视频横向对比、`health_trend` 健康度诊断与趋势研判、`report_builder` 生成可回溯报告、`work_overview` 作品概览。文件头 front matter 声明触发词与允许的工具；正文就是注入提示词的方法论（执行步骤 / 口径 / 禁止事项） | `skill.route`（候选与得分）→ `skill.load`（命中触发词、工具白名单、来源、正文预览；未命中为 skipped） |
| **工具权限** | 载入 Skill 后，本轮可用工具收窄为 Skill 声明白名单的并集（始终保留 `list_works` 定位作品）；模型越权调用会被拒绝并把原因回传给模型，而不是崩溃 | `agent.load_tools`（本轮可用 / 全部工具 / 是否白名单收窄）；越权工具节点标红 `tool_not_allowed` |
| **多轮思考** | `agent.think` 每轮一个节点，记录 thought、决策、耗时、Token；细节对话页逐轮实时展示 | `agent.think` ×N，父节点为对应工具调用 |
| **历史上下文** | 同一会话的**全部**先前来回都带入（不再只带最近 8 条）：总字符在 `HISTORY_CHAR_BUDGET`（默认 6000 字，约 7~8k token）以内时全部原文带入；超出时从**最早的来回**开始折叠成摘要（每个提问原样保留 + 回答开头要点，不丢轮次），较新的来回保持完整原文；摘要最多占预算 35%，极端情况再压成一行提问。单条异常超长（>4000 字）才截断单条 | `agent.load_history`（来回数 / 折叠数 / 保留原文数 / 带入字符 / 估算 Token / 预算） |
| **上下文压缩** | 本轮提问内超过 2 轮工具往返后，把更早的往返折叠成一段摘要（调用行 + 结果摘要），只保留最近 2 轮原文，防止 TPM 限流撞墙；与历史上下文预算互不挤占 | `agent.compress`（折叠消息数 / 保留原文数 / 节省字符） |
| **记忆召回 / 写入** | 只认用户明确表达（「记住…」「我以后都…」「我是…UP主」「我关注…」）才写入，不偷偷记录；每次提问自动召回最近且相关的记忆注入系统提示词；侧栏可查看与忘记 | `memory.recall`、`memory.write`（抽取结果 / 新写入 / 去重跳过） |

> Skill 路由是确定性的规则打分（触发词命中 +2，阈值 2，最多取 2 个），零 Token、可单测；想加一个新 Skill 只需在 `src/vid_insights/pipeline/skills/` 放一个 `.md` 文件，无需改代码。

命令行方式：

```bash
.venv/bin/vid-insights ingest BV1GJ411x7h7      # 采集（评论默认100条、弹幕500条）
.venv/bin/vid-insights report BV1GJ411x7h7 --llm  # 生成报告（--llm 需配置 key）
.venv/bin/vid-insights ask "BV1GJ411x7h7 的评论主要在说什么？"   # Agent 会话（LLM 多轮工具调用）
.venv/bin/vid-insights runs                     # 查看执行记录
.venv/bin/python -m pytest -q               # 单元测试
```

## 七、配置（复制 `.env.example` 为 `.env`）

| 变量 | 说明 |
| --- | --- |
| `VID_INSIGHTS_DB_URL` | 留空=本地 SQLite；部署填 PostgreSQL 连接串 |
| `VID_INSIGHTS_BILI_RATE` | B 站请求间隔秒数，保持 ≥1，宁慢勿封 |
| `VID_INSIGHTS_BILI_COOKIE` / `VID_INSIGHTS_BILI_COOKIE_FILE` | **可选但强烈建议**：B 站登录 Cookie（含 `SESSDATA`）。匿名调用评论接口时 B 站每页只回 3 条且 `is_end=True`，无法翻页；带上登录态才能正常翻页拉满（凭证只存本机，不进 git） |
| `VID_INSIGHTS_LLM_BASE_URL / _API_KEY / _MODEL` | OpenAI 兼容接口（如 `https://api.deepseek.com/v1` + `deepseek-chat`）；**留空则全流程零费用跑通**，自动用规则版分析 |
| `VID_INSIGHTS_CORS_ORIGINS` | 前端部署后改成你的 Cloudflare Pages 域名 |
| `VID_INSIGHTS_AGENT_*`（轮次/Token/工具超时/上下文字节）、`VID_INSIGHTS_LLM_MIN_INTERVAL` | Agent 治理参数，全部有默认值，详见 [docs/CONFIG.md](docs/CONFIG.md) |

## 八、API 一览

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| POST | `/api/ingest` | `{bvid, max_comments?}` 采集入库 |
| POST | `/api/report` | `{work_pk 或 bvid, use_llm?}` 生成报告 |
| POST | `/api/agent/ask` | `{question, work_pk?, model?, history?}` Agent 会话：LLM 多轮工具调用回答库内数据问题（同步返回） |
| POST | `/api/agent/stream` | 同上，SSE 流式：`data: {type: start\|node\|thinking\|thought\|tool\|answer\|done\|error, …}`，前端细节对话页使用 |
| POST | `/api/agent/cancel/{run_id}` | 请求停止一次正在进行的流式会话（模型返回当前步骤后以 cancelled 收尾并记入 Trace） |
| GET | `/api/skills` | 已注册 Skill 清单（触发词、工具白名单、正文预览） |
| GET / POST / DELETE | `/api/memories`、`/api/memories/{id}` | 长期记忆的查看、手动添加、忘记 |
| GET | `/api/works` | 已入库作品 + 最新快照 |
| GET | `/api/runs` | 执行记录 |
| GET | `/api/trace/{run_id}` | 执行树（节点父子/耗时/Token/起止时间/attrs）+ 运行汇总 |
| GET | `/api/reports` | 报告列表（每作品仅保留最新一份，含 `comments_at_generation / current_comments / is_stale / is_latest`） |
| GET | `/api/reports/{run_id}` | 单份报告 JSON（主题、统计口径、覆盖率、质量指标） |
| GET | `/api/reports/{run_id}/html` | 报告 HTML 原文件 |
| GET | `/api/ready` | 就绪探针（数据库可用） |

## 八·五、工程治理与文档

为了让「报告可信、执行可解释、运行可维护」，项目补齐了以下治理能力（细节见 `docs/`）：

- **数据覆盖率可追溯**：每次采集写入 `ingest_coverages`（一级/楼中楼/全站/覆盖率/采集方式）；报告与看板都披露，不再把「只采到 3 条」当「采完了」。
- **报告扣紧**：每条引用必须回溯到库内真实评论（ID 精确 + 正文兜底），核验通过率写入 `stats/quality`；报告含「数据来源与口径」「局限与说明」。
- **报告不只看评论区**：把已采集的视频简介、标签、章节、UP 主资料、字幕摘要（有则用）和指标快照（播放/点赞/投币/收藏/分享 + 互动率 + 相邻快照变化）带进 MD/HTML 报告与报告页，并给出「章节 × 弹幕热度」；未取得字幕时明确标注内容侧覆盖边界。
- **报告可视化**：情绪环形图、覆盖率堆叠条（平台计数 vs 接口可枚举 vs 折叠差额）、主题声量条形图、讨论面正/中/负堆叠条、评论量按天柱状图、弹幕热度柱状图（峰值高亮）、高赞 TOP5 点赞条——全部内联 SVG/HTML 生成，HTML 报告与看板报告视图都有，离线可用、可直接打印。
- **每个作品只留最新报告**：重新生成时替换旧 `analysis_reports` 记录并清理旧文件，不存历史版本；数据增长而尚未重生成时仍标「数据已过期」，可一键「用最新数据重新生成」。
- **Agent 治理**：`agent.policy` 记录模型/轮次/Token/超时/上下文字节/工具白名单；上下文超字节硬上限直接拒绝（`MODEL_CONTEXT_TOO_LARGE`），每轮发送前重查；`agent.verify` 对最终回答做数字/引文回检（不过退回改 1 次，仍不过标注）；工具带超时、限流重试一次、合作式取消（`generate_report` 超时后不再写库）、副作用工具超时后本轮 `blocked`。
- **运维**：`vid-insights doctor` 自检、`vid-insights prune` 清理过期 Trace/报告、`/api/ready` 就绪探针、`.github/workflows/ci.yml` 自动跑测试与离线冒烟。

文档索引：

| 文档 | 内容 |
| --- | --- |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 分层、数据模型、采集→报告流程、报告扣紧、报告唯一性 |
| [docs/CONFIG.md](docs/CONFIG.md) | 全部环境变量：默认值、生效边界、交叉校验 |
| [docs/GOVERNANCE.md](docs/GOVERNANCE.md) | Agent 决策所有权、预算硬边界、工具执行、Trace 字段、已知限制 |
| [docs/OPS.md](docs/OPS.md) | 启动/停止、健康就绪、清理、备份、部署、常见故障、回归 |
| [docs/EVAL.md](docs/EVAL.md) | 离线评测与验收清单、真实模型 golden set、扩展到真实数据的口径 |
| [docs/AGENT-DESIGN.md](docs/AGENT-DESIGN.md) | **Agent 设计导读**：Loop / Tool / Skill / Context / Memory / Verify / Trace / Governance 逐模块对照代码与设计取舍 |

### 学习路线：怎么把这个项目读成 Agent 教材

1. **先跑再读**：`python examples/mini_agent.py --demo`（6 个场景的 Trace 直接打印在终端）→ 对照 `docs/AGENT-DESIGN.md` 第 2~8 节。
2. **读循环**：`src/vid_insights/pipeline/agent.py` 的 `ask()`（752 行起），按 Trace 节点名找每个阶段：`agent.intent` → `memory.recall` → `skill.route` → `skill.load` → `agent.load_tools` → `agent.load_history` → `agent.policy` → `agent.think` ↔ `tool.*` → `agent.verify` → `agent.answer`。
3. **读测试**：`tests/test_agent.py` 用 `chat_fn` 注入脚本化假模型，每个测试就是一个可运行的实验（预算耗尽、Skill 白名单、重复调用、上下文压缩、取消……）。
4. **改一点**：加一个 Skill 只需在 `src/vid_insights/pipeline/skills/` 放一个带 front matter 的 `.md`；加一个工具只需写函数并登记到 `TOOLS`。
5. **看治理**：`docs/GOVERNANCE.md` 的「决策所有权」表 + `docs/AGENT-DESIGN.md` 第 8 节。
6. **看验证与评测**：`agent.verify`（回答数字 / 引文回检）在 `docs/AGENT-DESIGN.md` 第 2 节；`examples/agent_eval.py --list` 看真实模型 golden set 的 12 道题。

> 命名：品牌、发行名、CLI 主命令统一为 **Vid Insights / `vid-insights`**；Python 包名为 `vid_insights`（`import vid_insights`），环境变量前缀 `VID_INSIGHTS_*`，数据库文件 `data/vid_insights.db`。

## 九、设计取舍与合规

- **只采公开数据**（B 站公开接口，匿名可读），全局限速，不做登录爬取、不做批量抓站；
- 抖音侧走**官方开放平台授权**（当前官方能力已收窄为"自己的作品+文本+收藏"，实测记录在《[项目框架规划](docs/项目框架规划.md)》），评论/弹幕等互动数据分析以 B 站为主战场；
- 报告可信度靠**引用核验**保证：结论必须能回溯到真实原话，核验不过自动剔除；
- LLM 可选：不配 key 全流程照跑（规则版），配了 key 主题归纳质量更高，Token 消耗记入 Trace 账本。
- Agent 只读库内数据（generate_report 除外）；单次提问内轮次（默认 6）与 Token（默认 48000，按 usage 累计；历史上下文每轮都会随 prompt 重发，所以预算要容得下「历史 + 最多 6 轮思考」）双预算治理，超限强制作答，全程可追踪；历史上下文的长度由独立的字符预算（默认 6000 字）治理，两者互不挤占；
- Agent 治理补齐 Skill（方法论 + 工具白名单）与长期记忆（仅显式表达才写入，可查看可删除），Skill 路由与记忆抽取都是可解释的规则，不额外消耗 Token。

## 十、路线图

| 里程碑 | 内容 | 状态 |
| --- | --- | --- |
| M0 | B 站全链路：采集→落库→报告→看板→Trace | ✅ 已跑通 |
| M1 | 抖音官方授权链路（douyin-open-cli 登录态复用，自己的作品与统计） | 待做 |
| M2 | 常驻采集调度（关键词监控、每日快照、指标增量）+ 预警状态机 | 待做 |
| M3 | Agent 会话（对库内数据提问，工具调用 + 轮次/预算治理）：细节对话页 + `/api/agent/ask` + `vid-insights ask`，Trace 全程可观测；已补 Skill 路由/读取/白名单、长期记忆召回/写入、上下文压缩埋点与 SSE 流式可视化 | ✅ 已跑通 |
| M4 | ~~楼中楼评论~~ ✅ 已实现（主评论 Top-N 的子回复入库）；B 站搜索选题、指标趋势图 | 部分完成 |
| M5 | MCP Server（把查询/报告能力暴露给任意 MCP 客户端） | 待做 |

## 常见问题

- **评论只抓到 3 条 / 已采评论远少于全站？** 这是 B 站对**匿名**评论接口的现行限制：即使 WBI 签名正确、游标分页代码正常，匿名请求 `x/v2/reply/wbi/main` 每页也只返回 3 条且 `cursor.is_end=True`、`next_offset` 为空（2026-12 实测，换设备指纹/加浏览器头均无效）。**解决办法（无需手动改配置）**：在网页端点「扫码登录 B 站」或直接重新采集被截断的视频——系统会自动弹出登录二维码，用手机 B 站 App 扫码并在手机上点「确认登录」即可；Cookie 只保存在本机 `data/bili_cookie.json`（0600 权限，不回传前端、不上传第三方），登录成功后自动用登录态重采刚才那个视频，评论即可正常翻页拉满。也可以手动在 `.env` 配置 `VID_INSIGHTS_BILI_COOKIE` / `VID_INSIGHTS_BILI_COOKIE_FILE`（优先级更高）。系统会做覆盖率诊断：当服务端提前 `is_end` 导致「实际抓到 < 全站评论数」时，采集 Trace 的 `bilibili.fetch_comments` 节点会标红并写明原因，看板 KPI 显示「已采评论 / 全站 N」并高亮提示，不会再把「只抓了 3 条」当成「抓完了」。

### B 站扫码登录（前端输入链接即可采集）

- **入口**：分析面板顶部「扫码登录 B 站」按钮、启动页的登录链接、评论覆盖率提示条里的「扫码登录并重新采集」；匿名采集被截断时（只拿到 3 条一级评论）在报告生成后自动弹出。
- **流程**：`POST /api/bili/login/qr` 生成 B 站官方登录二维码（SVG，纯本地 `segno` 渲染）→ 前端每 1.5s 轮询 `POST /api/bili/login/poll`，实时显示「等待扫码 → 已扫码，请在手机上确认登录 → 登录成功」以及二维码倒计时、过期后一键刷新 → 登录成功后 Cookie 写入本机 `data/bili_cookie.json`（0600），接口只返回脱敏摘要（昵称 / 保存时间 / 是否含 SESSDATA），**任何接口都不会把 Cookie 值回传给前端**。
- **自动重采（后台任务 + 进度轮询）**：从覆盖率提示进入扫码（或采集被截断时自动弹出）时，请求会带 `reingest_bvid`；登录成功后后端启动后台线程用新登录态重采并重新生成报告（约 1~2 分钟，受 1.2s/请求限速约束），`poll` 接口立即返回、不阻塞；弹窗内实时显示「正在用登录态采集评论… 已用 N 秒 → 评论已采完，正在重新生成报告… → 重采完成：评论 X 条 + 楼中楼 Y 条 / 全站 Z 条 · 报告已重新生成」，完成后看板与评论列表自动刷新。进度接口 `GET /api/bili/login/reingest`；`VID_INSIGHTS_BILI_AUTO_REINGEST=0` 可关闭自动重采。
- **退出登录**：`DELETE /api/bili/login` 删除本机 Cookie 文件，界面按钮同步变为未登录。
- 相关接口：`GET /api/bili/login/status`、`POST /api/bili/login/qr`、`POST /api/bili/login/poll`、`GET /api/bili/login/reingest`、`DELETE /api/bili/login`。
- **已登录但评论数还是比「平台计数」少？** 这是正常现象：B 站返回的 `all_count` 包含被平台折叠、仅 App 可见、已过滤的评论，分页接口翻到空页为止只能枚举其中一部分（实测某视频平台计数 89、接口可枚举 49、差额 40）。报告与看板现在把「平台计数 / 接口可枚举 / 差额」分开披露，并说明差额是平台端取不到的，不再误报为「漏采」或「覆盖不足」。只有匿名采集（每页 3 条、`capped=true`）才是真截断，需要扫码登录。
- **报告里的「主题样本」是什么？** LLM 模式现在把**全部**去重后评论分批送入模型（每批 ≤120 条且 ≤9000 字符；小样本一次调用直接出主题，大样本带「已有主题目录」逐批归并，由代码按主题累计计数），不再只取点赞前 120 条；规则模式用全部评论按反馈维度分桶。报告会写明本次实际分了几个批次、覆盖了多少条。
- **采集报 RATE_LIMITED？** B 站风控，等几分钟重试，或调大 `VID_INSIGHTS_BILI_RATE`。
- **报告里没有主题？** 评论太少（<2 条/桶不成主题），调大评论上限或换评论多的视频。

---

## 简历可摘：项目亮点与技术栈

> 面向简历的浓缩表述（按「做了什么 → 怎么做的 → 体现了什么能力」组织）。

**Vid Insights · 视频观众洞察 Agent（个人项目）**

- **技术栈**：Python 3.11 / FastAPI / SQLAlchemy / SQLite(PostgreSQL 可切) / 原生 JS 零构建前端 / OpenAI 兼容 LLM / Jinja2 / 内联 SVG。
- **全链路**：输入 B 站链接 → 作品/WBI 签名评论/楼中楼/弹幕采集 → 清洗去重与情感分类 → 主题归纳（LLM 全量分批 / 规则兜底）→ 引用核验 → 可打印 HTML 报告 + 五视图 Web 看板；全程 Trace JSONL 可观测。
- **可信度治理**：
  - 引用核验：每条主题引用必须回溯到库内真实评论（ID 精确 + 正文兜底），统计核验通过率；
  - 数据覆盖率诊断：区分「平台计数 / 接口可枚举 / 折叠差额」，匿名限流时自动弹出官方扫码登录并在后台重采（二维码本地 SVG 渲染，Cookie 仅存本机 0600）；
  - 每个作品只保留最新一份报告：重新生成时替换旧记录与旧文件，不存历史版本；数据增长后标「已过期」并支持一键重生成。
- **Agent 工程治理**：Skill 注册表（方法论 + 工具白名单）、长期记忆显式写入与召回、全量历史上下文折叠、执行策略快照 `agent.policy`（字节预算硬上限、轮次/Token/超时、工具限流重试、取消信号）、SSE 流式步骤可视化。
- **可视化**：10 类纯内联 SVG/HTML 图表（情绪环、覆盖率堆叠条、评论按天柱、弹幕时间轴密度曲线、主题声量、讨论面正/中/负堆叠、情感对比、关键词云、高赞 TOP、引用核验），离线可用、零图表库依赖；看板与报告页分离，遵循「摘要在板、详情在页」。
- **工程化**：80 项 pytest 单测 + 无网络离线冒烟 + GitHub Actions CI；`vid-insights doctor/prune` 运维命令、健康/就绪探针、配置目录与架构/治理/运维/评测文档齐全。

**量化指标（真实运行数据）**：单视频最高采集 810+ 条评论（含楼中楼）与 395 条弹幕；报告引用核验通过率 100%；扫码登录后台重采将匿名 3 条提升到全接口可枚举量；测试 80 项全通过，零外部图表库、零构建步骤。
