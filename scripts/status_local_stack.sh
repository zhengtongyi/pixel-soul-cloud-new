#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=../deploy/local/bin/common.sh
source "$ROOT_DIR/deploy/local/bin/common.sh"

service_status_line asr "$ASR_PORT"
service_status_line tts "$TTS_PORT"
service_status_line gateway "$GATEWAY_PORT"
