#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-python3}"
cd "$ROOT_DIR"

if [[ -d ".venv" ]]; then
  source .venv/bin/activate
fi

"$PYTHON_BIN" -m unittest discover -s cloud_new/tests/app
"$PYTHON_BIN" -m unittest discover -s cloud_new/tests/pipeline
"$PYTHON_BIN" -m unittest discover -s cloud_new/tests/asr_client
"$PYTHON_BIN" -m unittest discover -s cloud_new/tests/tts_client
"$PYTHON_BIN" -m unittest discover -s cloud_new/tests/agent_client
"$PYTHON_BIN" -m unittest discover -s cloud_new/tests/audio
