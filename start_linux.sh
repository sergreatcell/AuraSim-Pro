#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
PYTHON="${PYTHON:-}"
if [[ -z "$PYTHON" ]]; then
  for candidate in python3.12 python3.11 python3.10 python3; do
    if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import sys; raise SystemExit(not ((3, 10) <= sys.version_info < (3, 14)))'; then
      PYTHON="$candidate"
      break
    fi
  done
fi
if [[ -z "$PYTHON" ]]; then
  echo "Python 3.10–3.13 is required." >&2
  exit 1
fi
if [[ ! -x .venv/bin/python ]]; then "$PYTHON" -m venv .venv; fi
source .venv/bin/activate
python -m pip install -r requirements.txt
if [[ ! -s data/autoeq_index.json || ! -s data/bundled_presets.json ]]; then
  python autoeq_fetcher.py --bundle
fi
python desktop_app.py
