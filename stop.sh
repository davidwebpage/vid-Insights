#!/usr/bin/env bash
# 停止 Vid Insights 后台服务
if pkill -f "vid-insights serve" 2>/dev/null; then
  echo "✅ Vid Insights 已停止"
else
  echo "服务本来就没在运行"
fi
