#!/bin/bash
# AgentStack Portal 启动脚本（先解析绝对路径再 cd，幂等重启）
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"
pkill -f portal_server.py 2>/dev/null
sleep 1
nohup python3 portal_server.py >> portal.log 2>&1 &
PID=$!
sleep 1.5
if kill -0 $PID 2>/dev/null; then
  echo "Portal 已启动，PID $PID"
  echo "浏览器访问: http://$(hostname -I | awk '{print $1}'):8200/"
  echo "停止: pkill -f portal_server.py"
else
  echo "[启动失败] 最近日志："
  tail -5 portal.log
  exit 1
fi
