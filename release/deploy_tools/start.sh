#!/usr/bin/env bash
# start.sh — 启动从 0 部署向导（release 包内 deploy_tools/）
# 用法：bash deploy_tools/start.sh  → 浏览器打开 http://<本机IP>:8300
# 说明：优先 systemd-run 瞬态单元（独立 cgroup，安装过程不受门户/容器操作连带）；
#       不可用时退回 nohup。
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BASE="$(cd "$SCRIPT_DIR/.." && pwd)"
mkdir -p "$SCRIPT_DIR/wizard_logs" "$SCRIPT_DIR/wizard_state"
PY=/usr/bin/python3.11; [ -x "$PY" ] || PY=/usr/bin/python3

# v3.4 防旧包：release 根必须有 VERSION（与部署载荷名一致）；缺失即拒绝启动
if [ -f "$BASE/VERSION" ]; then
    echo "部署载荷版本: $(cat "$BASE/VERSION")"
else
    echo "[阻断] 缺少 $BASE/VERSION —— 疑似旧版部署载荷。" >&2
    echo "       请重新解包完整源码与部署载荷，覆盖本目录后再运行。" >&2
    exit 1
fi

# 旧实例先停（瞬态单元 + 裸进程两种可能）
systemctl stop agent-bootstrap 2>/dev/null
pkill -f "deploy_tools/wizard.py" 2>/dev/null; sleep 1

# 清理上次遗留的 agent-bootstrap 单元（systemd-run --collect 停止后仍留 static 占位，
# 不清理会导致下次 systemd-run 报 "Unit already exists" 而启动失败 —— 重启后必然踩到）
systemctl stop agent-bootstrap >/dev/null 2>&1 || true
systemctl reset-failed agent-bootstrap >/dev/null 2>&1 || true

if command -v systemd-run >/dev/null 2>&1 \
   && systemd-run --collect --unit=agent-bootstrap \
        --setenv=WIZARD_PORT=8300 --setenv=PYTHONPATH="$SCRIPT_DIR/vendor" \
        "$PY" "$SCRIPT_DIR/wizard.py" >>"$SCRIPT_DIR/wizard_logs/server.log" 2>&1; then
    :
else
    # 回退：systemd-run 不可用或失败（单元名被占用等）→ nohup 直启，保证一条命令能起来
    echo "[提示] systemd-run 启动失败，回退 nohup 直启"
    WIZARD_PORT=8300 PYTHONPATH="$SCRIPT_DIR/vendor" \
        setsid "$PY" "$SCRIPT_DIR/wizard.py" >>"$SCRIPT_DIR/wizard_logs/server.log" 2>&1 < /dev/null &
    disown 2>/dev/null || true
fi
sleep 1
if ! (curl -s -o /dev/null -m 3 "http://127.0.0.1:8300/api/state"); then
    echo "[错误] 向导启动失败，最近日志："; tail -20 "$SCRIPT_DIR/wizard_logs/server.log"; exit 1
fi
IP=$(hostname -I | awk '{print $1}')
echo "向导已启动：http://${IP}:8300/"
echo "停止：systemctl stop agent-bootstrap（或 pkill -f deploy_tools/wizard.py）"
