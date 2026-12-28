# 运维手册（Operations）

## 1. 启动 / 停止

```bash
cd vid_insights
./start.sh                 # 后台启动（默认 127.0.0.1:8000）
./stop.sh                  # 停止
# 或直接：
.venv/bin/vid_insights serve --host 127.0.0.1 --port 8000
```

前端是静态文件，改 `web/` 下文件后**无需重启**，浏览器刷新即可（注意 `index.html` 里资源 `?v=` 版本号）。

## 2. 健康与就绪

| 接口 | 用途 |
| --- | --- |
| `GET /api/health` | 存活探针 |
| `GET /api/ready` | 就绪探针（实际执行 `SELECT 1`，数据库不可用返回 503） |

## 3. 自检

```bash
vid-insights doctor        # 数据目录可写 / 数据库连接 / LLM / segno
vid-insights runs --limit 10   # 最近执行记录
```

## 4. 数据保留与清理

Trace 与报告文件会持续增长，定期清理：

```bash
vid-insights prune --dry-run                 # 先看会删什么
vid-insights prune --keep-traces 150 --keep-reports 60
```

- `--keep-traces`：保留最近 N 个 `.jsonl`；
- `--keep-reports`：保留最近 N 份报告（按 run 计，`.md`+`.html` 成对保留）。
- 数据库记录不会被删除（只删文件），如需彻底清理请在 SQL 层操作并先备份。

## 5. 备份

```bash
cp data/vid_insights.db data/backups/vid_insights-$(date +%F).db
tar czf data/backups/reports-$(date +%F).tgz data/reports
```

## 6. 部署（Docker Compose）

`docker-compose.yml` 提供 PostgreSQL + API。要点：
- 设置 `VID_INSIGHTS_DB_URL=postgresql+psycopg://…`；
- `VID_INSIGHTS_CORS_ORIGINS` 收敛为前端域名（不要用 `*`）；
- LLM 三项通过环境变量注入，不要写进镜像；
- 公网部署前**必须**补鉴权（当前接口无鉴权，见 `docs/GOVERNANCE.md` 已知限制）。

## 7. 常见故障

| 现象 | 排查 |
| --- | --- |
| 评论只有 3 条 | 匿名被平台限流；点「扫码登录 B 站」后重采（见 README） |
| 采集 HTTP 412 | B 站风控；等待冷却（十几分钟），调大 `VID_INSIGHTS_BILI_RATE` |
| 报告主题为空 | 评论太少或全被去重；调大评论上限或换视频 |
| Agent 报 `MODEL_CONTEXT_TOO_LARGE` | 上下文超字节上限；缩短问题或新开会话，或调大 `VID_INSIGHTS_AGENT_CONTEXT_MAX_BYTES` |
| 扫码后没反应 | 确认手机点了「确认登录」；弹窗会显示重采进度（约 1–2 分钟） |
| 报告「数据已过期」 | 视频评论已更新；点「用最新数据重新生成」 |

## 8. 回归验证

```bash
.venv/bin/python -m pytest -q      # 单元测试
.venv/bin/python tests/smoke.py  # 离线冒烟（无网络、无真实模型）
node --check src/vid_insights/web/app.js
node --check src/vid_insights/web/trace.js
```

CI 配置见 `.github/workflows/ci.yml`（push / PR 自动跑上述检查）。
