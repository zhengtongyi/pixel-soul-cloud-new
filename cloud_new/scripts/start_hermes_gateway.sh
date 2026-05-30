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
HERMES_PROFILE="${HERMES_PROFILE:-deepseek-v4-flash}"
HERMES_GATEWAY_HOST="${HERMES_GATEWAY_HOST:-127.0.0.1}"
HERMES_GATEWAY_PORT="${HERMES_GATEWAY_PORT:-8645}"
HERMES_GATEWAY_RUNTIME_DIR="${HERMES_GATEWAY_RUNTIME_DIR:-/tmp/pixel_soul_hermes}"
HERMES_GATEWAY_READY_TIMEOUT_S="${HERMES_GATEWAY_READY_TIMEOUT_S:-60}"
HERMES_GATEWAY_STOP_TIMEOUT_S="${HERMES_GATEWAY_STOP_TIMEOUT_S:-10}"

PID_FILE="$HERMES_GATEWAY_RUNTIME_DIR/gateway_${HERMES_GATEWAY_PORT}.pid"
LOG_FILE="$HERMES_GATEWAY_RUNTIME_DIR/gateway_${HERMES_GATEWAY_PORT}.log"

is_running() {
  local pid="$1"
  [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null
}

cmdline_of() {
  local pid="$1"
  tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true
}

is_hermes_gateway_process() {
  local pid="$1"
  local cmdline
  cmdline="$(cmdline_of "$pid")"
  [[ "$cmdline" == *"hermes"* && "$cmdline" == *"gateway"* && "$cmdline" == *"run"* && "$cmdline" == *"$HERMES_PROFILE"* ]]
}

find_hermes_gateway_pids() {
  local path pid
  for path in /proc/[0-9]*; do
    pid="${path##*/}"
    if is_running "$pid" && is_hermes_gateway_process "$pid"; then
      echo "$pid"
    fi
  done
}

is_port_ready() {
  python3 - "$HERMES_GATEWAY_HOST" "$HERMES_GATEWAY_PORT" <<'PY'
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
  while is_running "$pid"; do
    now="$(date +%s)"
    if (( now - started >= HERMES_GATEWAY_STOP_TIMEOUT_S )); then
      kill -9 "$pid" 2>/dev/null || true
      break
    fi
    sleep 1
  done
}

require_command() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "Missing command: $1" >&2
    exit 1
  fi
}

prepare_profile_home() {
  local profile_root="$HOME/.hermes/profiles/$HERMES_PROFILE"
  local profile_home="$profile_root/home"
  local profile_skills="$profile_root/skills"
  local home_hermes="$profile_home/.hermes"
  local home_skills="$home_hermes/skills"

  # Hermes tool shell 的 HOME 指向 profile/home；补齐 .hermes/skills 后，
  # skill 中的 ${HERMES_HOME:-$HOME/.hermes}/skills 默认路径能直接命中当前 profile。
  if [[ ! -d "$profile_home" || ! -d "$profile_skills" ]]; then
    return
  fi
  mkdir -p "$home_hermes"
  if [[ -e "$home_skills" && ! -L "$home_skills" ]]; then
    echo "Hermes profile home skills path exists and is not a symlink: $home_skills" >&2
    return 1
  fi
  ln -sfn "$profile_skills" "$home_skills"
}

mkdir -p "$HERMES_GATEWAY_RUNTIME_DIR"
require_command hermes
prepare_profile_home

if [[ -f "$PID_FILE" ]]; then
  existing_pid="$(cat "$PID_FILE")"
  if is_running "$existing_pid" && is_hermes_gateway_process "$existing_pid"; then
    if is_port_ready; then
      echo "Hermes gateway already ready: pid=$existing_pid host=$HERMES_GATEWAY_HOST port=$HERMES_GATEWAY_PORT profile=$HERMES_PROFILE"
      exit 0
    fi
    echo "Hermes gateway managed pid is alive but port is not ready; restarting: pid=$existing_pid" >&2
    terminate_pid "$existing_pid"
  fi
  rm -f "$PID_FILE"
fi

if is_port_ready; then
  mapfile -t pids < <(find_hermes_gateway_pids)
  if (( ${#pids[@]} > 0 )); then
    echo "${pids[0]}" > "$PID_FILE"
    echo "Hermes gateway already ready: pid=${pids[0]} host=$HERMES_GATEWAY_HOST port=$HERMES_GATEWAY_PORT profile=$HERMES_PROFILE"
    exit 0
  fi
  echo "Port already in use but no matching Hermes gateway process was found: $HERMES_GATEWAY_HOST:$HERMES_GATEWAY_PORT" >&2
  exit 1
fi

nohup hermes -p "$HERMES_PROFILE" gateway run --accept-hooks > "$LOG_FILE" 2>&1 < /dev/null &
pid="$!"
echo "$pid" > "$PID_FILE"

started="$(date +%s)"
while is_running "$pid"; do
  if is_port_ready; then
    echo "Hermes gateway ready: pid=$pid host=$HERMES_GATEWAY_HOST port=$HERMES_GATEWAY_PORT profile=$HERMES_PROFILE log=$LOG_FILE"
    exit 0
  fi
  now="$(date +%s)"
  if (( now - started >= HERMES_GATEWAY_READY_TIMEOUT_S )); then
    echo "Hermes gateway did not become ready in ${HERMES_GATEWAY_READY_TIMEOUT_S}s: pid=$pid log=$LOG_FILE" >&2
    terminate_pid "$pid"
    rm -f "$PID_FILE"
    exit 1
  fi
  sleep 1
done

echo "Hermes gateway exited before becoming ready: pid=$pid log=$LOG_FILE" >&2
rm -f "$PID_FILE"
exit 1
