#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

"$ROOT_DIR/scripts/bootstrap_local_stack.sh"
"$ROOT_DIR/scripts/start_local_stack.sh"

if [[ "${PIXEL_SOUL_LOCAL_SKIP_SMOKE:-0}" == "1" ]]; then
  echo "[pixel-soul-local] skip smoke because PIXEL_SOUL_LOCAL_SKIP_SMOKE=1"
  exit 0
fi

"$ROOT_DIR/scripts/smoke_local_stack.sh"
