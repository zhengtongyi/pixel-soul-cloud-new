#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=../deploy/local/bin/common.sh
source "$ROOT_DIR/deploy/local/bin/common.sh"

create_venv() {
  local venv="$1"
  if [[ -x "$venv/bin/python" ]]; then
    log "reuse venv: $venv"
    return
  fi
  log "create venv: $venv"
  mkdir -p "$(dirname "$venv")"
  "$(python_bin)" -m venv "$venv"
}

pip_install() {
  local venv="$1"
  shift
  local index_url="${PIP_INDEX_URL:-https://mirrors.aliyun.com/pypi/simple/}"
  "$(venv_python "$venv")" -m pip install -U pip -i "$index_url"
  if command -v uv >/dev/null 2>&1; then
    uv pip install --python "$(venv_python "$venv")" --index-url "$index_url" "$@"
    return
  fi
  "$(venv_python "$venv")" -m pip install --prefer-binary -i "$index_url" "$@"
}

clone_repo() {
  local url="$1"
  local dst="$2"
  if [[ -d "$dst/.git" ]]; then
    log "reuse repo: $dst"
    return
  fi
  log "clone repo: $url -> $dst"
  mkdir -p "$(dirname "$dst")"
  git clone --recursive "$url" "$dst"
}

require_cosyvoice_matcha() {
  local matcha_dir="$COSYVOICE_REPO/third_party/Matcha-TTS/matcha"
  git -C "$COSYVOICE_REPO" submodule update --init --recursive
  if [[ ! -d "$matcha_dir" ]]; then
    log "CosyVoice Matcha-TTS submodule is missing: $matcha_dir"
    exit 1
  fi
}

download_model() {
  local venv="$1"
  local model_id="$2"
  local dst="$3"
  if [[ -d "$dst" && -n "$(find "$dst" -mindepth 1 -maxdepth 1 2>/dev/null)" ]]; then
    log "reuse model: $dst"
    return
  fi
  log "download model: $model_id -> $dst"
  mkdir -p "$dst"
  MODEL_ID="$model_id" MODEL_DIR="$dst" "$(venv_python "$venv")" - <<'PY'
import os
from modelscope import snapshot_download

snapshot_download(
    os.environ["MODEL_ID"],
    local_dir=os.environ["MODEL_DIR"],
)
PY
}

write_configs() {
  log "write local client configs: $CONFIG_DIR"
  mkdir -p "$CONFIG_DIR"
  cat > "$CONFIG_DIR/asr_client.config.json" <<JSON
{
  "default_provider": "qwen3_api",
  "providers": {
    "qwen3_api": {
      "enabled": true,
      "url": "http://127.0.0.1:${ASR_PORT}",
      "model": "Qwen3-ASR-0.6B",
      "language": null,
      "timeout_s": 120,
      "max_queue_size": 2
    }
  }
}
JSON
  cat > "$CONFIG_DIR/tts_client.config.json" <<JSON
{
  "default_provider": "cosyvoice_api",
  "providers": {
    "cosyvoice_api": {
      "url": "http://127.0.0.1:${TTS_PORT}",
      "model_version": "Fun-CosyVoice3-0.5B-2512",
      "default_voice_id": "default",
      "default_format": "wav",
      "max_text_chars": 120,
      "max_queue_size": 1,
      "timeout_s": 240,
      "warmup_interval_s": 10,
      "voices": {
        "default": {
          "prompt_wav_path": "../../../cloud_new/clients/tts_client/voice/voice0_template.wav",
          "prompt_text_path": "../../../cloud_new/clients/tts_client/voice/voice0_template.txt"
        }
      }
    }
  }
}
JSON
  cat > "$CONFIG_DIR/agent_client.config.json" <<JSON
{
  "default_provider": "${PIXEL_SOUL_LOCAL_AGENT_PROVIDER:-mock}",
  "providers": {
    "mock": {
      "max_text_chars": 4000,
      "timeout_s": 5,
      "streaming": true
    },
    "openai_chat": {
      "url": "http://127.0.0.1:${HERMES_PORT:-8645}/v1/chat/completions",
      "model": "${AGENT_MODEL:-deepseek-v4-flash}",
      "api_key_env": "API_SERVER_KEY",
      "session_header": "X-Hermes-Session-Id",
      "max_text_chars": 4000,
      "timeout_s": 120,
      "streaming": true,
      "hermes": {
        "profile": "${HERMES_PROFILE:-deepseek-v4-flash}",
        "port": ${HERMES_PORT:-8645}
      }
    }
  }
}
JSON
}

create_venv "$GATEWAY_VENV"
pip_install "$GATEWAY_VENV" -r "$ROOT_DIR/requirements.txt"

clone_repo "$QWEN3_REPO_URL" "$QWEN3_REPO"
create_venv "$ASR_VENV"
if [[ "${PIXEL_SOUL_ASR_STREAMING:-0}" == "1" ]]; then
  pip_install "$ASR_VENV" -e "$QWEN3_REPO" fastapi "uvicorn[standard]" python-multipart modelscope soundfile librosa
else
  pip_install "$ASR_VENV" -e "$QWEN3_REPO" fastapi "uvicorn[standard]" python-multipart modelscope torch torchaudio soundfile librosa
fi
if [[ "${PIXEL_SOUL_ASR_STREAMING:-0}" == "1" ]]; then
  # vLLM 对 torch/torchaudio 有严格版本要求，streaming 模式必须让 vLLM 决定依赖版本。
  pip_install "$ASR_VENV" "vllm==0.14.0"
fi
download_model "$ASR_VENV" "$QWEN3_MODEL_ID" "$QWEN3_MODEL_DIR"

clone_repo "$COSYVOICE_REPO_URL" "$COSYVOICE_REPO"
require_cosyvoice_matcha
create_venv "$TTS_VENV"
if [[ -f "$COSYVOICE_REPO/requirements.txt" ]]; then
  pip_install "$TTS_VENV" -r "$COSYVOICE_REPO/requirements.txt"
else
  pip_install "$TTS_VENV" fastapi "uvicorn[standard]" modelscope torch torchaudio
fi
pip_install "$TTS_VENV" python-multipart
download_model "$TTS_VENV" "$COSYVOICE_MODEL_ID" "$COSYVOICE_MODEL_DIR"

write_configs
log "bootstrap done"
