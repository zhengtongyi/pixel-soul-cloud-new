#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=../deploy/local/bin/common.sh
source "$ROOT_DIR/deploy/local/bin/common.sh"

# 反向停止，避免 gateway 继续向 provider 发请求。
stop_recorded_service gateway
stop_recorded_service tts
stop_recorded_service asr
