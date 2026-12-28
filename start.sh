#!/usr/bin/env bash
# Vid Insights 一键启动：首次自动建环境装依赖；服务已在运行则直接打开网页。
# 用法：双击 启动VidInsights.command，或终端执行 ./start.sh
set -e
cd "$(dirname "$0")"
URL="http://127.0.0.1:8000"
LOG="$PWD/data/serve.log"
mkdir -p data

echo "[1/3] 检查环境…"
if [ ! -x .venv/bin/python ]; then
  echo "      首次运行：创建虚拟环境并安装依赖（约 1 分钟）…"
  uv venv --python python3 .venv 2>/dev/null || python3 -m venv .venv
  if command -v uv >/dev/null 2>&1; then
    UV_CACHE_DIR="${UV_CACHE_DIR:-$PWD/.uvcache}" uv pip install -p .venv/bin/python -q -e .
  else
    .venv/bin/pip install -q -e .
  fi
fi
[ -f .env ] || cp .env.example .env

echo "[2/3] 检查服务…"
if curl -s -m 2 "$URL/api/health" >/dev/null 2>&1; then
  echo "      服务已在运行"
else
  echo "      后台启动服务（日志: data/serve.log）…"
  nohup .venv/bin/vid-insights serve --host 127.0.0.1 --port 8000 >> "$LOG" 2>&1 &
  ok=""
  for _ in $(seq 1 30); do
    sleep 1
    if curl -s -m 2 "$URL/api/health" >/dev/null 2>&1; then ok=1; break; fi
  done
  if [ -z "$ok" ]; then
    echo "      ❌ 启动失败，最近日志："
    tail -5 "$LOG"
    exit 1
  fi
fi

echo "[3/3] 打开看板 $URL"
if [ -z "$VID_INSIGHTS_NO_OPEN" ]; then
  open "$URL" 2>/dev/null || true
fi
echo "✅ Vid Insights 已就绪：$URL （停止请双击 停止VidInsights.command 或执行 ./stop.sh）"
