# 配置目录（Configuration）

所有配置都通过环境变量读取，也可写在项目根 `.env`（不覆盖已有环境变量）。
下表「默认值」来自 `src/vid_insights/settings.py`；生产部署如需调参，改环境变量并重启。

## 1. 存储与目录

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `VID_INSIGHTS_DATA_DIR` | `<项目>/data` | 数据库、Trace、报告、Cookie 的根目录 |
| `VID_INSIGHTS_DB_URL` | `sqlite:///<data>/vid_insights.db` | 部署可切 `postgresql+psycopg://…` |

## 2. 采集（B 站）

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `VID_INSIGHTS_BILI_RATE` | `1.2` | 单个请求最小间隔（秒）；调大更稳但更慢 |
| `VID_INSIGHTS_BILI_COOKIE` | 空 | 登录态 Cookie 整串（含 `SESSDATA`），优先级最高 |
| `VID_INSIGHTS_BILI_COOKIE_FILE` | 空 | Cookie 文件路径（替代长串环境变量） |
| `VID_INSIGHTS_BILI_AUTO_REINGEST` | `1` | 扫码登录成功后自动用登录态重采，`0` 关闭 |

> 扫码登录保存的 Cookie 位于 `<data>/bili_cookie.json`（0600），仅本机、不回传前端。

## 3. LLM

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `VID_INSIGHTS_LLM_BASE_URL` | 空 | OpenAI 兼容 `…/v1` |
| `VID_INSIGHTS_LLM_API_KEY` | 空 | 未配置则报告走规则版、Agent 不可用 |
| `VID_INSIGHTS_LLM_MODEL` | 空 | 需在 `ALLOWED_MODELS` 白名单内 |
| `VID_INSIGHTS_LLM_MIN_INTERVAL` | `8` | 同进程两次调用最小间隔（秒），防 RPM 限流（有锁串行） |

> 主题归纳分批参数在 `src/vid_insights/pipeline/llm.py`：`BATCH_MAX=120` 条/批、`BATCH_CHAR_BUDGET=9000` 字符/批。批次越多调用次数越多（受上面的最小间隔约束），评论很多时耗时线性增长。

## 4. Agent 治理

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `VID_INSIGHTS_AGENT_MAX_ROUNDS` | `6` | 单次提问最多「模型思考」轮次 |
| `VID_INSIGHTS_AGENT_MAX_TOKENS` | `48000` | 单次提问入+出 Token 预算 |
| `VID_INSIGHTS_AGENT_TOOL_TIMEOUT` | `45` | 单次工具调用超时（秒） |
| `VID_INSIGHTS_AGENT_CONTEXT_MAX_BYTES` | `262144` | 发给模型的上下文 UTF-8 字节硬上限：进循环前 + 每轮发送前各查一次，超限先折叠，仍超则拒绝（不截断证据） |

## 5. Web

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `VID_INSIGHTS_CORS_ORIGINS` | `*` | 逗号分隔；上线请收敛为前端域名 |

## 6. 生效边界与校验

- **启动生效**：以上全部在进程启动时读取，修改需重启；
- **交叉校验**：`context_max_bytes` 必须 ≥ 当前必要上下文，否则 Agent 会返回 `MODEL_CONTEXT_TOO_LARGE`（进循环前）或以 `agent.context_stop` 收尾（循环中）；
- **快照**：每次 Agent 执行把生效值写入 Trace 的 `agent.policy` 节点，便于事后核对「当时的配置」。

## 7. 自检

```bash
vid-insights doctor     # 打印数据目录/数据库/LLM/segno 状态
curl -s localhost:8000/api/health   # 存活
curl -s localhost:8000/api/ready    # 就绪（含数据库可用）
```
