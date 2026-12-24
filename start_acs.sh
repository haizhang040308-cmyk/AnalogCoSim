#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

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
  echo "[ERROR] Python 3.8+ not found. Please install python3 or run: module load python3"
  exit 1
fi

echo "========================================================================"
echo "  AnalogCoSim 模拟芯片设计联合AI仿真平台启动中 (自动选择空闲端口 + 浏览器)"
echo "  Python: $PY_BIN"
echo "========================================================================"
exec "$PY_BIN" backend/acs_server.py --host 127.0.0.1 --port 8765 --auto-port --auto-open "$@"
