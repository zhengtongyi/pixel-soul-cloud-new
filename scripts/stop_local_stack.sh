#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=../deploy/local/bin/common.sh
source "$ROOT_DIR/deploy/local/bin/common.sh"

# 反向停止，避免 gateway 继续向 provider 发请求。
stop_recorded_service gateway
if ! GPT_SOVITS_PORT="$TTS_PORT" bash "$ROOT_DIR/cloud_new/scripts/stop_gpt_sovits_api.sh"; then
  log "GPT-SoVITS stop failed; continue stopping local stack services"
fi
if ! PIXEL_SOUL_ASR_PORT="$ASR_PORT" bash "$ROOT_DIR/cloud_new/scripts/stop_funasr_api.sh"; then
  log "Fun-ASR stop failed"
  exit 1
fi
if ! PIXEL_SOUL_ASR_PORT="$ASR_PORT" bash "$ROOT_DIR/cloud_new/scripts/stop_qwen3_asr_api.sh"; then
  log "Qwen3 ASR stop failed"
  exit 1
fi
