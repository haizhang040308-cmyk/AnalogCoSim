#!/usr/bin/env bash
# ==============================================================================
# start_company_server.sh — Air-Gapped Company Linux Server 1-Command Launcher
# ==============================================================================
# Usage after uploading & unzipping AnalogCoSim_Portable_Share.zip on ANY company
# intranet / VDI / Citrix Linux server (0 internet, 0 pip install required!):
#
#   bash start_company_server.sh                   # Loopback only (Citrix/VNC browser)
#   bash start_company_server.sh --lan             # Accessible across company intranet IP
#   bash start_company_server.sh --root /proj/work # Limit file browser to /proj/work
#   bash start_company_server.sh --port 8800       # Custom starting port
# ==============================================================================
set -e
cd "$(dirname "$0")"

BIND_HOST="127.0.0.1"
BROWSE_ROOT="$HOME"
START_PORT=8765
CHECK_ONLY=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --lan) BIND_HOST="0.0.0.0"; shift ;;
    --root)
      if [[ -z "${2:-}" ]]; then echo "[ERROR] --root requires a directory path"; exit 1; fi
      BROWSE_ROOT="$2"; shift 2 ;;
    --port)
      if [[ -z "${2:-}" ]]; then echo "[ERROR] --port requires a port number"; exit 1; fi
      START_PORT="$2"; shift 2 ;;
    --check-only) CHECK_ONLY=1; shift ;;
    *) shift ;;
  esac
done

PY_BIN=""
for cand in python3 python /usr/bin/python3 /usr/local/bin/python3; do
  if command -v "$cand" >/dev/null 2>&1; then
    if "$cand" -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >/dev/null 2>&1; then
      PY_BIN="$cand"
      break
    fi
  fi
done

if [[ -z "$PY_BIN" ]]; then
  echo "[ERROR] 未检测到 Python 3.8+，请先加载公司基础模块 (如 module load python3)。"
  exit 1
fi

if [[ "$CHECK_ONLY" == "1" ]]; then
  echo "[OK] Detected Python 3.8+: $PY_BIN ($("$PY_BIN" --version 2>&1))"
  echo "[OK] browse_root=$BROWSE_ROOT host=$BIND_HOST start_port=$START_PORT"
  exit 0
fi

HOST_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || hostname)"
echo "========================================================================"
echo "  AnalogCoSim 公司内网服务器一键启动器（零外网 / 零第三方依赖）"
echo "  - Python 解释器        : $PY_BIN"
echo "  - 仿真文件浏览器根目录 : $BROWSE_ROOT"
echo "  - 自动寻找空闲端口起点 : $START_PORT (被占用会自动顺延)"
echo "  - 本机/VNC 浏览器访问  : http://127.0.0.1:<自动分配端口>"
if [[ "$BIND_HOST" == "0.0.0.0" ]]; then
echo "  - 公司内网同事/本机访问: http://${HOST_IP}:<自动分配端口>"
else
echo "  - 如需给同网段访问可加 : bash start_company_server.sh --lan"
fi
echo "========================================================================"

AUTO_OPEN_FLAG=""
if [[ -n "${DISPLAY:-}" ]]; then
  AUTO_OPEN_FLAG="--auto-open"
fi

exec "$PY_BIN" backend/acs_server.py \
  --host "$BIND_HOST" \
  --port "$START_PORT" \
  --auto-port $AUTO_OPEN_FLAG \
  --browse-root "$BROWSE_ROOT"
