#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

PYTHON="${PYTHON:-}"
if [[ -z "$PYTHON" ]]; then
  for candidate in python3.12 python3.11 python3.10 python3; do
    if command -v "$candidate" >/dev/null 2>&1; then
      version="$($candidate -c 'import sys; print(sys.version_info >= (3, 10) and sys.version_info < (3, 14))' 2>/dev/null || true)"
      if [[ "$version" == "True" ]]; then PYTHON="$candidate"; break; fi
    fi
  done
fi
if [[ -z "$PYTHON" ]]; then
  echo "需要 Python 3.10–3.13（推荐 3.11），请先安装。" >&2
  exit 1
fi

if [[ ! -x .venv/bin/python ]]; then
  "$PYTHON" -m venv .venv
fi
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt

# 首次启动自动缓存 AutoEq 官方索引与真实旗舰预装包；失败时绝不生成假数据。
if [[ ! -s data/autoeq_index.json || ! -s data/bundled_presets.json ]]; then
  echo "正在获取 AutoEq 官方真实数据。若网络受限，请先设置 HTTPS_PROXY 环境变量。"
  .venv/bin/python autoeq_fetcher.py --bundle
fi

if .venv/bin/python -c "import socket; s=socket.socket(); s.settimeout(0.3); raise SystemExit(s.connect_ex(('127.0.0.1',8765)) != 0)"; then
  echo "8765 端口已有服务。请先关闭旧 AuraSim 桌面客户端或 uvicorn 进程，再重新启动。" >&2
  exit 1
fi

exec .venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port 8765
