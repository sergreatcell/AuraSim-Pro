#!/usr/bin/env bash
set -euo pipefail
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"

trap 'code=$?; if [[ $code -ne 0 ]]; then printf "\nAuraSim Pro 已退出，错误码：%s。按回车关闭窗口。" "$code"; read -r; fi' EXIT

if [[ ! -x .venv/bin/python ]]; then
  PYTHON=""
  for candidate in python3.12 python3.11 python3.10 python3; do
    if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import sys; raise SystemExit(not ((3, 10) <= sys.version_info < (3, 14)))'; then
      PYTHON="$candidate"
      break
    fi
  done
  if [[ -z "$PYTHON" ]]; then
    echo "需要 Python 3.10–3.13（推荐 3.11），请先安装。" >&2
    exit 1
  fi
  "$PYTHON" -m venv .venv
fi

# 显式激活项目虚拟环境，确保双击与终端启动使用完全相同的依赖。
source .venv/bin/activate
if ! python -m pip install -r requirements.txt; then
  echo "依赖安装未完整成功；若仅 pywebview 安装失败，将自动尝试 Chrome/Edge 窗口。" >&2
fi

if [[ ! -s data/autoeq_index.json || ! -s data/bundled_presets.json ]]; then
  python autoeq_fetcher.py --bundle
fi

python desktop_app.py
