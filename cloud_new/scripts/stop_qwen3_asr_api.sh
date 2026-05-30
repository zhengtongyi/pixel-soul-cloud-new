#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
# shellcheck source=../../deploy/local/bin/common.sh
source "$ROOT_DIR/deploy/local/bin/common.sh"

ASR_HEALTH_HOST="${PIXEL_SOUL_ASR_HEALTH_HOST:-127.0.0.1}"
ASR_STOP_TIMEOUT_S="${PIXEL_SOUL_ASR_STOP_TIMEOUT_S:-20}"

cmdline_of() {
  local pid="$1"
  tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true
}

is_qwen3_asr_process() {
  local pid="$1"
  local cmdline
  cmdline="$(cmdline_of "$pid")"
  [[ "$cmdline" == *"uvicorn"* && "$cmdline" == *"$ASR_WRAPPER_MODULE"* && "$cmdline" == *"--port $ASR_PORT"* ]]
}

find_qwen3_asr_pids() {
  local path pid
  for path in /proc/[0-9]*; do
    pid="${path##*/}"
    if pid_alive "$pid" && is_qwen3_asr_process "$pid"; then
      echo "$pid"
    fi
  done
}

port_ready() {
  "$(python_bin)" - "$ASR_HEALTH_HOST" "$ASR_PORT" <<'PY'
import socket
import sys

host = sys.argv[1]
port = int(sys.argv[2])
sock = socket.socket()
sock.settimeout(1.0)
try:
    raise SystemExit(0 if sock.connect_ex((host, port)) == 0 else 1)
finally:
    sock.close()
PY
}

terminate_pid() {
  local pid="$1"
  local started now
  kill "$pid" 2>/dev/null || true
  started="$(date +%s)"
  while pid_alive "$pid"; do
    now="$(date +%s)"
    if (( now - started >= ASR_STOP_TIMEOUT_S )); then
      kill -9 "$pid" 2>/dev/null || true
      break
    fi
    sleep 1
  done
}

stopped=0
if [[ -f "$(service_pid_file asr)" ]]; then
  pid="$(read_service_pid asr || true)"
  if pid_alive "$pid"; then
    if ! is_qwen3_asr_process "$pid"; then
      echo "Refusing to stop pid=$pid because it does not look like Qwen3 ASR module=$ASR_WRAPPER_MODULE port=$ASR_PORT" >&2
      exit 1
    fi
    terminate_pid "$pid"
    stopped=1
  fi
  forget_service_pid asr
fi

if (( stopped == 0 )); then
  mapfile -t pids < <(find_qwen3_asr_pids)
  for pid in "${pids[@]}"; do
    terminate_pid "$pid"
    stopped=1
  done
fi

if port_ready; then
  echo "Qwen3 ASR API port is still open after stop attempt: ${ASR_HEALTH_HOST}:${ASR_PORT}" >&2
  exit 1
fi

if (( stopped == 1 )); then
  echo "Qwen3 ASR API stopped: host=$ASR_HEALTH_HOST port=$ASR_PORT module=$ASR_WRAPPER_MODULE"
else
  echo "Qwen3 ASR API already stopped: host=$ASR_HEALTH_HOST port=$ASR_PORT module=$ASR_WRAPPER_MODULE"
fi
