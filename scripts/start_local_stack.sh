#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=../deploy/local/bin/common.sh
source "$ROOT_DIR/deploy/local/bin/common.sh"

start_service() {
  local service="$1"
  local port="$2"
  local log_file="$3"
  shift 3

  if ! assert_port_available_for_service "$service" "$port"; then
    return
  fi

  log "starting $service on port $port"
  nohup "$@" > "$log_file" 2>&1 &
  local pid="$!"
  record_service_pid "$service" "$pid"
  sleep 1
  if ! pid_alive "$pid"; then
    log "$service failed to stay running; see $log_file"
    forget_service_pid "$service"
    exit 1
  fi
}

wait_http_health() {
  local service="$1"
  local url="$2"
  local started now
  started="$(date +%s)"
  while true; do
    local pid
    pid="$(read_service_pid "$service" || true)"
    if [[ -n "$pid" ]] && ! pid_alive "$pid"; then
      log "$service exited before health was ready; see $LOG_DIR/$service.log"
      forget_service_pid "$service"
      exit 1
    fi
    if "$(python_bin)" - "$url" <<'PY'
import json
import sys
from urllib import request

try:
    with request.urlopen(sys.argv[1], timeout=2.0) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
except Exception:
    raise SystemExit(1)
raise SystemExit(0 if payload.get("ok") is True else 1)
PY
    then
      log "$service health ready: $url"
      return
    fi
    now="$(date +%s)"
    if (( now - started >= ${PIXEL_SOUL_LOCAL_READY_TIMEOUT_S:-300} )); then
      log "$service health check timeout: $url"
      exit 1
    fi
    sleep 2
  done
}

if [[ ! -x "$(venv_python "$GATEWAY_VENV")" || ! -x "$(venv_python "$ASR_VENV")" || ! -x "$(venv_python "$TTS_VENV")" ]]; then
  log "missing venv; run scripts/bootstrap_local_stack.sh first"
  exit 1
fi

start_service asr "$ASR_PORT" "$LOG_DIR/asr.log" \
  env PYTHONPATH="$QWEN3_REPO:$ROOT_DIR/deploy/local" \
      QWEN3_ASR_MODEL_DIR="$QWEN3_MODEL_DIR" \
      "$(venv_python "$ASR_VENV")" -m uvicorn "$ASR_WRAPPER_MODULE" --host 0.0.0.0 --port "$ASR_PORT"
wait_http_health asr "http://127.0.0.1:${ASR_PORT}/health"

start_service tts "$TTS_PORT" "$LOG_DIR/tts.log" \
  env PYTHONPATH="$COSYVOICE_REPO:$COSYVOICE_REPO/third_party/Matcha-TTS:$ROOT_DIR/deploy/local" \
      COSYVOICE_MODEL_DIR="$COSYVOICE_MODEL_DIR" \
      "$(venv_python "$TTS_VENV")" -m uvicorn cosyvoice_wrapper:app --host 0.0.0.0 --port "$TTS_PORT"
wait_http_health tts "http://127.0.0.1:${TTS_PORT}/health"

start_service gateway "$GATEWAY_PORT" "$LOG_DIR/gateway.log" \
  env PYTHONPATH="$ROOT_DIR" \
      PIXEL_SOUL_ASR_CONFIG="$CONFIG_DIR/asr_client.config.json" \
      PIXEL_SOUL_TTS_CONFIG="$CONFIG_DIR/tts_client.config.json" \
      PIXEL_SOUL_AGENT_CONFIG="$CONFIG_DIR/agent_client.config.json" \
      CLOUD_NEW_PORT="$GATEWAY_PORT" \
      "$(venv_python "$GATEWAY_VENV")" -m cloud_new.app.server

"$ROOT_DIR/scripts/status_local_stack.sh"
host_ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
host_ip="${host_ip:-127.0.0.1}"
log "device websocket: ws://${host_ip}:${GATEWAY_PORT}"
