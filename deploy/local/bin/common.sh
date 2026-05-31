#!/usr/bin/env bash
set -euo pipefail

LOCAL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ROOT_DIR="$(cd "$LOCAL_DIR/../.." && pwd)"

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

AI_HOME="${PIXEL_SOUL_AI_HOME:-/root/ai/servers}"
ASR_PORT="${PIXEL_SOUL_ASR_PORT:-8001}"
TTS_PORT="${PIXEL_SOUL_TTS_PORT:-9880}"
GATEWAY_PORT="${PIXEL_SOUL_GATEWAY_PORT:-8765}"
if [[ "${PIXEL_SOUL_ASR_STREAMING:-0}" == "1" ]]; then
  ASR_WRAPPER_MODULE="${PIXEL_SOUL_ASR_WRAPPER_MODULE:-qwen3_asr_streaming_wrapper:app}"
else
  ASR_WRAPPER_MODULE="${PIXEL_SOUL_ASR_WRAPPER_MODULE:-qwen3_asr_wrapper:app}"
fi

CONFIG_DIR="$LOCAL_DIR/config"
RUN_DIR="$LOCAL_DIR/run"
LOG_DIR="$LOCAL_DIR/logs"
ASR_HOME="${ASR_HOME:-$AI_HOME/qwen3-asr}"

GATEWAY_VENV="$ROOT_DIR/.venv"

DEFAULT_ASR_VENV="$ASR_HOME/venv"
ASR_VENV="${ASR_VENV:-$DEFAULT_ASR_VENV}"

DEFAULT_QWEN3_REPO="$ASR_HOME/repo/Qwen3-ASR"
LEGACY_QWEN3_REPO="${HOME:-/root}/ai/Qwen3-ASR"
if [[ -z "${QWEN3_REPO:-}" && ! -d "$DEFAULT_QWEN3_REPO/.git" && -d "$LEGACY_QWEN3_REPO/.git" ]]; then
  QWEN3_REPO="$LEGACY_QWEN3_REPO"
else
  QWEN3_REPO="${QWEN3_REPO:-$DEFAULT_QWEN3_REPO}"
fi

DEFAULT_QWEN3_MODEL_DIR="$ASR_HOME/models/Qwen3-ASR-0.6B"
LEGACY_QWEN3_MODEL_DIR="$ASR_HOME/models/Qwen3-ASR-06B"
if [[ -z "${QWEN3_MODEL_DIR:-}" && ! -e "$DEFAULT_QWEN3_MODEL_DIR" && -d "$LEGACY_QWEN3_MODEL_DIR" ]]; then
  QWEN3_MODEL_DIR="$LEGACY_QWEN3_MODEL_DIR"
else
  QWEN3_MODEL_DIR="${QWEN3_MODEL_DIR:-$DEFAULT_QWEN3_MODEL_DIR}"
fi

QWEN3_REPO_URL="${QWEN3_REPO_URL:-https://github.com/QwenLM/Qwen3-ASR.git}"
QWEN3_MODEL_ID="${QWEN3_MODEL_ID:-Qwen/Qwen3-ASR-0.6B}"

mkdir -p "$CONFIG_DIR" "$RUN_DIR" "$LOG_DIR"

log() {
  printf '[pixel-soul-local] %s\n' "$*"
}

python_bin() {
  if [[ -n "${PYTHON_BIN:-}" ]]; then
    printf '%s\n' "$PYTHON_BIN"
    return
  fi
  if command -v python3 >/dev/null 2>&1; then
    printf '%s\n' "python3"
    return
  fi
  printf '%s\n' "python"
}

venv_python() {
  printf '%s/bin/python\n' "$1"
}

port_pids() {
  local port="$1"
  if command -v lsof >/dev/null 2>&1; then
    lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null | sort -u || true
    return
  fi
  if command -v ss >/dev/null 2>&1; then
    ss -ltnp "sport = :$port" 2>/dev/null \
      | sed -n 's/.*pid=\([0-9][0-9]*\).*/\1/p' \
      | sort -u || true
    return
  fi
  return 0
}

pid_alive() {
  local pid="$1"
  [[ -n "$pid" ]] && kill -0 "$pid" >/dev/null 2>&1
}

service_pid_file() {
  printf '%s/%s.pid\n' "$RUN_DIR" "$1"
}

read_service_pid() {
  local file
  file="$(service_pid_file "$1")"
  [[ -f "$file" ]] && tr -d '[:space:]' < "$file"
}

assert_port_available_for_service() {
  local service="$1"
  local port="$2"
  local expected_pid
  expected_pid="$(read_service_pid "$service" || true)"

  local pids
  pids="$(port_pids "$port" | tr '\n' ' ')"
  if [[ -z "${pids// /}" ]]; then
    return
  fi

  for pid in $pids; do
    if [[ -n "$expected_pid" && "$pid" == "$expected_pid" && "$(service_name_for_pid "$pid")" == "$service" ]]; then
      log "$service already listening on port $port pid=$pid"
      return 1
    fi
  done

  log "port $port is occupied by unknown process pid(s): $pids"
  log "refuse to start $service to avoid killing or hijacking an unrelated process"
  exit 1
}

service_name_for_pid() {
  local pid="$1"
  local marker="$RUN_DIR/$pid.service"
  [[ -f "$marker" ]] && tr -d '[:space:]' < "$marker"
}

record_service_pid() {
  local service="$1"
  local pid="$2"
  printf '%s\n' "$pid" > "$(service_pid_file "$service")"
  printf '%s\n' "$service" > "$RUN_DIR/$pid.service"
}

forget_service_pid() {
  local service="$1"
  local pid
  pid="$(read_service_pid "$service" || true)"
  rm -f "$(service_pid_file "$service")"
  [[ -n "$pid" ]] && rm -f "$RUN_DIR/$pid.service"
}

stop_recorded_service() {
  local service="$1"
  local pid
  pid="$(read_service_pid "$service" || true)"
  if [[ -z "$pid" ]]; then
    log "$service not recorded"
    return
  fi
  if [[ "$(service_name_for_pid "$pid")" != "$service" ]]; then
    log "$service pid file is stale or not owned by local stack: pid=$pid"
    forget_service_pid "$service"
    return
  fi
  if ! pid_alive "$pid"; then
    log "$service already stopped pid=$pid"
    forget_service_pid "$service"
    return
  fi

  log "stopping $service pid=$pid"
  kill "$pid"
  for _ in $(seq 1 20); do
    if ! pid_alive "$pid"; then
      forget_service_pid "$service"
      return
    fi
    sleep 0.5
  done
  log "$service did not exit after SIGTERM; leaving pid=$pid untouched"
}

service_status_line() {
  local service="$1"
  local port="$2"
  local pid
  pid="$(read_service_pid "$service" || true)"
  if [[ -n "$pid" && "$(service_name_for_pid "$pid")" == "$service" ]] && pid_alive "$pid"; then
    printf '%-12s running  pid=%s port=%s\n' "$service" "$pid" "$port"
    return
  fi
  local owner_pids
  owner_pids="$(port_pids "$port" | tr '\n' ' ')"
  if [[ -n "${owner_pids// /}" ]]; then
    printf '%-12s blocked  port=%s owner_pid=%s\n' "$service" "$port" "$owner_pids"
    return
  fi
  printf '%-12s stopped  port=%s\n' "$service" "$port"
}
