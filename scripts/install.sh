#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-python3}"
PIP_INDEX_URL="${PIP_INDEX_URL:-https://mirrors.aliyun.com/pypi/simple/}"

cd "$ROOT_DIR"

if [[ ! -d ".venv" ]]; then
  "$PYTHON_BIN" -m venv .venv
fi

source .venv/bin/activate
python -m pip install --upgrade pip -i "$PIP_INDEX_URL"
python -m pip install -r requirements.txt -i "$PIP_INDEX_URL"

echo "venv ready: $ROOT_DIR/.venv"
echo "next: cp .env.example .env && ./scripts/run_dev.sh"
