#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"

load_env_defaults() {
  local env_file="$ROOT_DIR/.env"
  local line key value
  [[ -f "$env_file" ]] || return 0
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line#"${line%%[![:space:]]*}"}"
    line="${line%"${line##*[![:space:]]}"}"
    [[ -z "$line" || "${line:0:1}" == "#" || "$line" != *"="* ]] && continue
    key="${line%%=*}"
    value="${line#*=}"
    key="${key%"${key##*[![:space:]]}"}"
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"
    [[ -z "$key" || -n "${!key-}" ]] && continue
    if [[ "$value" == \"*\" && "$value" == *\" ]]; then
      value="${value:1:${#value}-2}"
    elif [[ "$value" == \'*\' && "$value" == *\' ]]; then
      value="${value:1:${#value}-2}"
    fi
    export "$key=$value"
  done < "$env_file"
}

load_env_defaults
# shellcheck source=../../deploy/local/bin/common.sh
source "$ROOT_DIR/deploy/local/bin/common.sh"

resolve_asr_streaming_enabled_from_config() {
  local config_path="${PIXEL_SOUL_ASR_CONFIG:-$CONFIG_DIR/asr_client.config.json}"
  [[ -f "$config_path" ]] || return 0
  "$(python_bin)" - "$config_path" <<'PY'
import json
import sys

path = sys.argv[1]
try:
    payload = json.loads(open(path, "r", encoding="utf-8").read())
except Exception:
    raise SystemExit(0)
provider = str(payload.get("default_provider") or "").strip()
providers = payload.get("providers") or {}
provider_payload = providers.get(provider) if isinstance(providers, dict) else None
value = None
if isinstance(provider_payload, dict) and "streaming_enabled" in provider_payload:
    value = provider_payload.get("streaming_enabled")
elif "streaming_enabled" in payload:
    value = payload.get("streaming_enabled")
if isinstance(value, bool):
    print("1" if value else "0")
elif isinstance(value, str):
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        print("1")
    elif normalized in {"0", "false", "no", "off"}:
        print("0")
PY
}

ASR_STREAMING_FROM_CONFIG="$(resolve_asr_streaming_enabled_from_config || true)"
if [[ "$ASR_STREAMING_FROM_CONFIG" == "1" ]]; then
  ASR_WRAPPER_MODULE="qwen3_asr_streaming_wrapper:app"
elif [[ "$ASR_STREAMING_FROM_CONFIG" == "0" ]]; then
  ASR_WRAPPER_MODULE="qwen3_asr_wrapper:app"
fi

ASR_BIND_HOST="${PIXEL_SOUL_ASR_HOST:-0.0.0.0}"
ASR_HEALTH_HOST="${PIXEL_SOUL_ASR_HEALTH_HOST:-127.0.0.1}"
ASR_READY_TIMEOUT_S="${PIXEL_SOUL_ASR_READY_TIMEOUT_S:-${PIXEL_SOUL_LOCAL_READY_TIMEOUT_S:-300}}"
ASR_STOP_TIMEOUT_S="${PIXEL_SOUL_ASR_STOP_TIMEOUT_S:-20}"
ASR_LOG_FILE="${PIXEL_SOUL_ASR_LOG_FILE:-$LOG_DIR/asr.log}"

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

health_ready() {
  "$(python_bin)" - "http://${ASR_HEALTH_HOST}:${ASR_PORT}/health" <<'PY'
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
}

wait_health_ready() {
  local pid="$1"
  local started now
  started="$(date +%s)"
  while pid_alive "$pid"; do
    if health_ready; then
      echo "Qwen3 ASR API ready: pid=$pid host=$ASR_BIND_HOST port=$ASR_PORT module=$ASR_WRAPPER_MODULE log=$ASR_LOG_FILE"
      return
    fi
    now="$(date +%s)"
    if (( now - started >= ASR_READY_TIMEOUT_S )); then
      echo "Qwen3 ASR API did not become ready in ${ASR_READY_TIMEOUT_S}s: pid=$pid log=$ASR_LOG_FILE" >&2
      terminate_pid "$pid"
      forget_service_pid asr
      exit 1
    fi
    sleep 2
  done
  echo "Qwen3 ASR API exited before becoming ready: pid=$pid log=$ASR_LOG_FILE" >&2
  forget_service_pid asr
  exit 1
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

if [[ ! -x "$(venv_python "$ASR_VENV")" ]]; then
  echo "Missing ASR venv python: $(venv_python "$ASR_VENV")" >&2
  echo "Run scripts/bootstrap_local_stack.sh first." >&2
  exit 1
fi
if [[ ! -d "$QWEN3_REPO" ]]; then
  echo "Missing Qwen3 ASR repo: $QWEN3_REPO" >&2
  echo "Run scripts/bootstrap_local_stack.sh first." >&2
  exit 1
fi

if [[ -f "$(service_pid_file asr)" ]]; then
  existing_pid="$(read_service_pid asr || true)"
  if pid_alive "$existing_pid" && is_qwen3_asr_process "$existing_pid"; then
    if health_ready; then
      echo "Qwen3 ASR API already ready: pid=$existing_pid host=$ASR_BIND_HOST port=$ASR_PORT module=$ASR_WRAPPER_MODULE"
      exit 0
    fi
    echo "Qwen3 ASR managed pid is alive but health is not ready; restarting: pid=$existing_pid" >&2
    terminate_pid "$existing_pid"
  fi
  forget_service_pid asr
fi

port_owners="$(port_pids "$ASR_PORT" | tr '\n' ' ')"
if [[ -n "${port_owners// /}" ]]; then
  mapfile -t pids < <(find_qwen3_asr_pids)
  if (( ${#pids[@]} > 0 )); then
    record_service_pid asr "${pids[0]}"
    wait_health_ready "${pids[0]}"
    exit 0
  fi
  echo "Port already in use but no matching Qwen3 ASR process was found: ${ASR_BIND_HOST}:${ASR_PORT} owner_pid=$port_owners" >&2
  exit 1
fi

mkdir -p "$(dirname "$ASR_LOG_FILE")"
nohup env PYTHONPATH="$QWEN3_REPO:$ROOT_DIR/deploy/local" \
    QWEN3_ASR_MODEL_DIR="$QWEN3_MODEL_DIR" \
    "$(venv_python "$ASR_VENV")" -m uvicorn "$ASR_WRAPPER_MODULE" --host "$ASR_BIND_HOST" --port "$ASR_PORT" \
    > "$ASR_LOG_FILE" 2>&1 < /dev/null &

pid="$!"
record_service_pid asr "$pid"
wait_health_ready "$pid"
