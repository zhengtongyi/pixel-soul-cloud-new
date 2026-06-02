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

FUNASR_HOME="${FUNASR_HOME:-$AI_HOME/Fun-ASR}"
FUNASR_VENV="${FUNASR_VENV:-$FUNASR_HOME/venv}"
FUNASR_MODEL_DIR="${FUNASR_MODEL_DIR:-$FUNASR_HOME/models}"
FUNASR_MODEL="${FUNASR_MODEL:-fun-asr-nano}"
FUNASR_DEVICE="${FUNASR_DEVICE:-cuda:0}"
FUNASR_START_MODE="${FUNASR_START_MODE:-wrapper}"
FUNASR_PIP_PACKAGES="${FUNASR_PIP_PACKAGES:-funasr modelscope fastapi uvicorn python-multipart torch torchaudio}"
ASR_BIND_HOST="${PIXEL_SOUL_ASR_HOST:-0.0.0.0}"
ASR_HEALTH_HOST="${PIXEL_SOUL_ASR_HEALTH_HOST:-127.0.0.1}"
ASR_READY_TIMEOUT_S="${PIXEL_SOUL_ASR_READY_TIMEOUT_S:-${PIXEL_SOUL_LOCAL_READY_TIMEOUT_S:-300}}"
ASR_STOP_TIMEOUT_S="${PIXEL_SOUL_ASR_STOP_TIMEOUT_S:-20}"
ASR_LOG_FILE="${PIXEL_SOUL_ASR_LOG_FILE:-$LOG_DIR/asr.log}"
FUNASR_SMOKE_AUDIO="${FUNASR_SMOKE_AUDIO:-$FUNASR_MODEL_DIR/example/zh.mp3}"
FUNASR_WARMUP_ENABLED="${FUNASR_WARMUP_ENABLED:-1}"
FUNASR_WARMUP_AUDIO="${FUNASR_WARMUP_AUDIO:-$ROOT_DIR/cloud_new/tests/wav/audio_weather1.wav}"
FUNASR_WARMUP_TIMEOUT_S="${FUNASR_WARMUP_TIMEOUT_S:-60}"

cmdline_of() {
  local pid="$1"
  tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true
}

is_funasr_process() {
  local pid="$1"
  local cmdline
  cmdline="$(cmdline_of "$pid")"
  [[ "$cmdline" == *"--port $ASR_PORT"* ]] && {
    [[ "$cmdline" == *"funasr-server"* || "$cmdline" == *"funasr_asr_wrapper:app"* ]]
  }
}

is_qwen3_asr_process() {
  local pid="$1"
  local cmdline
  cmdline="$(cmdline_of "$pid")"
  [[ "$cmdline" == *"uvicorn"* && "$cmdline" == *"--port $ASR_PORT"* ]] && {
    [[ "$cmdline" == *"qwen3_asr_wrapper:app"* || "$cmdline" == *"qwen3_asr_streaming_wrapper:app"* ]]
  }
}

find_funasr_pids() {
  local path pid
  for path in /proc/[0-9]*; do
    pid="${path##*/}"
    if pid_alive "$pid" && is_funasr_process "$pid"; then
      echo "$pid"
    fi
  done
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

ensure_funasr_venv() {
  local python
  python="$(venv_python "$FUNASR_VENV")"
  if [[ -x "$python" ]] && "$python" - <<'PY' >/dev/null 2>&1; then
import importlib.util

required = ["fastapi", "funasr", "uvicorn", "multipart", "torch"]
raise SystemExit(0 if all(importlib.util.find_spec(name) for name in required) else 1)
PY
    return
  fi
  mkdir -p "$FUNASR_HOME"
  if [[ ! -x "$python" ]]; then
    if command -v uv >/dev/null 2>&1; then
      uv venv --seed "$FUNASR_VENV"
    else
      "$(python_bin)" -m venv "$FUNASR_VENV"
    fi
  fi
  if command -v uv >/dev/null 2>&1; then
    uv pip install --python "$python" -U pip setuptools wheel
    # shellcheck disable=SC2086
    uv pip install --python "$python" $FUNASR_PIP_PACKAGES
  else
    "$python" -m ensurepip --upgrade >/dev/null 2>&1 || true
    "$python" -m pip install -U pip setuptools wheel
    # shellcheck disable=SC2086
    "$python" -m pip install $FUNASR_PIP_PACKAGES
  fi
}

health_ready() {
  "$(python_bin)" - "$ASR_HEALTH_HOST" "$ASR_PORT" "$FUNASR_SMOKE_AUDIO" "$FUNASR_MODEL" <<'PY'
import json
import socket
import sys
import uuid
from pathlib import Path
from urllib import error, request

host, port, smoke_audio, model = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
base = f"http://{host}:{port}"

try:
    with request.urlopen(base + "/health", timeout=2.0) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if payload.get("ok") is True:
        raise SystemExit(0)
except Exception:
    pass

sock = socket.socket()
sock.settimeout(1.0)
try:
    if sock.connect_ex((host, port)) != 0:
        raise SystemExit(1)
finally:
    sock.close()

path = Path(smoke_audio)
if not path.is_file():
    raise SystemExit(0)

boundary = "----PixelSoulFunASR" + uuid.uuid4().hex
body = b"".join(
    [
        f"--{boundary}\r\n".encode("ascii"),
        b'Content-Disposition: form-data; name="model"\r\n\r\n',
        model.encode("utf-8"),
        b"\r\n",
        f"--{boundary}\r\n".encode("ascii"),
        f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'.encode("ascii"),
        b"Content-Type: audio/wav\r\n\r\n",
        path.read_bytes(),
        b"\r\n",
        f"--{boundary}--\r\n".encode("ascii"),
    ]
)
req = request.Request(
    base + "/v1/audio/transcriptions",
    data=body,
    headers={"Content-Type": f"multipart/form-data; boundary={boundary}", "Accept": "application/json"},
    method="POST",
)
try:
    with request.urlopen(req, timeout=30.0) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
except (TimeoutError, OSError, error.HTTPError, json.JSONDecodeError):
    raise SystemExit(1)
text = payload.get("text")
raise SystemExit(0 if isinstance(text, str) and text.strip() else 1)
PY
}

warmup_ready() {
  [[ "$FUNASR_WARMUP_ENABLED" == "0" || "$FUNASR_WARMUP_ENABLED" == "false" ]] && return 0

  local warmup_audio="$FUNASR_WARMUP_AUDIO"
  if [[ ! -f "$warmup_audio" && -f "$FUNASR_SMOKE_AUDIO" ]]; then
    warmup_audio="$FUNASR_SMOKE_AUDIO"
  fi
  if [[ ! -f "$warmup_audio" ]]; then
    echo "Fun-ASR warmup skipped: audio file not found: $FUNASR_WARMUP_AUDIO" >&2
    return 0
  fi

  "$(python_bin)" - "$ASR_HEALTH_HOST" "$ASR_PORT" "$warmup_audio" "$FUNASR_MODEL" "$FUNASR_WARMUP_TIMEOUT_S" <<'PY'
import json
import sys
import time
import uuid
from pathlib import Path
from urllib import request

host, port, audio, model, timeout_s = sys.argv[1], int(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], float(sys.argv[5])
base = f"http://{host}:{port}"
boundary = "----PixelSoulFunASRWarmup" + uuid.uuid4().hex
body = b"".join(
    [
        f"--{boundary}\r\n".encode("ascii"),
        b'Content-Disposition: form-data; name="model"\r\n\r\n',
        model.encode("utf-8"),
        b"\r\n",
        f"--{boundary}\r\n".encode("ascii"),
        b'Content-Disposition: form-data; name="language"\r\n\r\n',
        b"zh",
        b"\r\n",
        f"--{boundary}\r\n".encode("ascii"),
        f'Content-Disposition: form-data; name="file"; filename="{audio.name}"\r\n'.encode("utf-8"),
        b"Content-Type: application/octet-stream\r\n\r\n",
        audio.read_bytes(),
        b"\r\n",
        f"--{boundary}--\r\n".encode("ascii"),
    ]
)
req = request.Request(
    base + "/v1/audio/transcriptions",
    data=body,
    headers={"Content-Type": f"multipart/form-data; boundary={boundary}", "Accept": "application/json"},
    method="POST",
)
started_at = time.monotonic()
with request.urlopen(req, timeout=timeout_s) as resp:
    payload = json.loads(resp.read().decode("utf-8"))
text = payload.get("text")
elapsed_ms = int((time.monotonic() - started_at) * 1000)
if not isinstance(text, str) or not text.strip():
    raise SystemExit("Fun-ASR warmup returned empty transcript")
print(f"Fun-ASR warmup done: audio={audio} elapsed_ms={elapsed_ms} text={text.strip()}")
PY
}

wait_health_ready() {
  local pid="$1"
  local started now
  started="$(date +%s)"
  while pid_alive "$pid"; do
    if health_ready; then
      warmup_ready
      echo "Fun-ASR API ready: pid=$pid host=$ASR_BIND_HOST port=$ASR_PORT mode=$FUNASR_START_MODE log=$ASR_LOG_FILE"
      return
    fi
    now="$(date +%s)"
    if (( now - started >= ASR_READY_TIMEOUT_S )); then
      echo "Fun-ASR API did not become ready in ${ASR_READY_TIMEOUT_S}s: pid=$pid log=$ASR_LOG_FILE" >&2
      terminate_pid "$pid"
      forget_service_pid asr
      exit 1
    fi
    sleep 2
  done
  echo "Fun-ASR API exited before becoming ready: pid=$pid log=$ASR_LOG_FILE" >&2
  forget_service_pid asr
  exit 1
}

if [[ ! -d "$FUNASR_MODEL_DIR" ]]; then
  echo "Missing Fun-ASR model dir: $FUNASR_MODEL_DIR" >&2
  exit 1
fi
ensure_funasr_venv

if [[ -f "$(service_pid_file asr)" ]]; then
  existing_pid="$(read_service_pid asr || true)"
  if pid_alive "$existing_pid" && is_funasr_process "$existing_pid"; then
    if health_ready; then
      warmup_ready
      echo "Fun-ASR API already ready: pid=$existing_pid host=$ASR_BIND_HOST port=$ASR_PORT"
      exit 0
    fi
    echo "Fun-ASR managed pid is alive but health is not ready; restarting: pid=$existing_pid" >&2
    terminate_pid "$existing_pid"
  elif pid_alive "$existing_pid" && is_qwen3_asr_process "$existing_pid"; then
    echo "Replacing Qwen3 ASR on port $ASR_PORT with Fun-ASR: pid=$existing_pid" >&2
    terminate_pid "$existing_pid"
  fi
  forget_service_pid asr
fi

port_owners="$(port_pids "$ASR_PORT" | tr '\n' ' ')"
if [[ -n "${port_owners// /}" ]]; then
  mapfile -t funasr_pids < <(find_funasr_pids)
  if (( ${#funasr_pids[@]} > 0 )); then
    record_service_pid asr "${funasr_pids[0]}"
    wait_health_ready "${funasr_pids[0]}"
    exit 0
  fi
  for pid in $port_owners; do
    if is_qwen3_asr_process "$pid"; then
      echo "Replacing Qwen3 ASR on port $ASR_PORT with Fun-ASR: pid=$pid" >&2
      terminate_pid "$pid"
      continue
    fi
    echo "Port already in use but no matching Fun-ASR/Qwen3 ASR process was found: ${ASR_BIND_HOST}:${ASR_PORT} owner_pid=$port_owners" >&2
    exit 1
  done
fi

mkdir -p "$(dirname "$ASR_LOG_FILE")"
if [[ "$FUNASR_START_MODE" == "cli" && -x "$FUNASR_VENV/bin/funasr-server" ]]; then
  nohup env FUNASR_MODEL_DIR="$FUNASR_MODEL_DIR" FUNASR_MODEL="$FUNASR_MODEL" FUNASR_DEVICE="$FUNASR_DEVICE" \
    "$FUNASR_VENV/bin/funasr-server" --device "$FUNASR_DEVICE" --host "$ASR_BIND_HOST" --port "$ASR_PORT" \
    > "$ASR_LOG_FILE" 2>&1 < /dev/null &
else
  FUNASR_START_MODE="wrapper"
  nohup env PYTHONPATH="$ROOT_DIR/deploy/local:$ROOT_DIR" \
    FUNASR_MODEL_DIR="$FUNASR_MODEL_DIR" \
    FUNASR_MODEL="$FUNASR_MODEL" \
    FUNASR_DEVICE="$FUNASR_DEVICE" \
    "$(venv_python "$FUNASR_VENV")" -m uvicorn funasr_asr_wrapper:app --host "$ASR_BIND_HOST" --port "$ASR_PORT" \
    > "$ASR_LOG_FILE" 2>&1 < /dev/null &
fi

pid="$!"
record_service_pid asr "$pid"
wait_health_ready "$pid"
