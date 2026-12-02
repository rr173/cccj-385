#!/usr/bin/env bash
# 停止由 start.sh / server.py 启动的本工作坊 HTTP 服务（按监听端口定位，避免误杀）。
set -euo pipefail
PORT="${PORT:-8000}"
PIDS="$(ss -tlnp 2>/dev/null | grep -E ":${PORT}[[:space:]]" | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u || true)"
if [ -z "$PIDS" ]; then
  echo "端口 ${PORT} 没有监听中的服务"
else
  for p in $PIDS; do
    echo "停止端口 ${PORT} 上的服务 pid=${p}"
    kill "$p" 2>/dev/null || true
  done
  sleep 1
  for p in $PIDS; do kill -9 "$p" 2>/dev/null || true; done
fi
