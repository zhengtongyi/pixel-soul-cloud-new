#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=../deploy/local/bin/common.sh
source "$ROOT_DIR/deploy/local/bin/common.sh"

service_status_line asr "$ASR_PORT"
tts_pids="$(port_pids "$TTS_PORT" | tr '\n' ' ')"
if [[ -n "${tts_pids// /}" ]]; then
  printf '%-12s running  port=%s owner_pid=%s\n' "tts" "$TTS_PORT" "$tts_pids"
else
  printf '%-12s stopped  port=%s\n' "tts" "$TTS_PORT"
fi
service_status_line gateway "$GATEWAY_PORT"
