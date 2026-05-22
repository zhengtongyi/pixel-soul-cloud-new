from __future__ import annotations

import os
import threading
import time
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile


app = FastAPI(title="Pixel Soul Qwen3-ASR Streaming Wrapper")
_MODEL: Any | None = None
_LOCK = threading.RLock()
_SESSIONS: dict[str, "_StreamingSession"] = {}
_DEFAULT_SESSION_IDLE_TTL_S = 300.0


@dataclass
class _StreamingSession:
    state: Any
    created_at: float
    last_seen: float


@app.on_event("startup")
def load_model_on_startup() -> None:
    # 启动期加载 vLLM backend；streaming API 只在 Qwen3ASRModel.LLM 上可用。
    _get_model()


@app.get("/health")
def health() -> dict[str, object]:
    with _LOCK:
        _cleanup_stale_sessions_locked()
        sessions = len(_SESSIONS)
    return {
        "ok": _MODEL is not None,
        "model_path": _model_path(),
        "streaming": True,
        "backend": "vllm",
        "sessions": sessions,
    }


@app.post("/v1/audio/transcriptions")
async def transcribe(
    file: UploadFile = File(...),
    language: str | None = Form(default=None),
) -> dict[str, object]:
    started = time.monotonic()
    suffix = Path(file.filename or "audio.wav").suffix or ".wav"
    content = await file.read()

    # 保留旧 one-shot endpoint，避免启用 streaming wrapper 后旧 smoke 和回滚路径失效。
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temp_file:
        audio_path = Path(temp_file.name)
        temp_file.write(content)

    try:
        result = _get_model().transcribe(audio=str(audio_path), language=_normalize_language(language))
    except Exception as exc:  # pragma: no cover - depends on local model/runtime
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    finally:
        audio_path.unlink(missing_ok=True)

    return {
        "text": _extract_text(result),
        "language": language,
        "bytes_len": len(content),
        "elapsed_ms": _elapsed_ms(started),
    }


@app.post("/v1/audio/streaming/start")
def start_stream(language: str | None = Query(default=None)) -> dict[str, object]:
    started = time.monotonic()
    model = _get_model()
    state = model.init_streaming_state(
        language=_normalize_language(language),
        unfixed_chunk_num=int(os.environ.get("QWEN3_ASR_UNFIXED_CHUNK_NUM", "2")),
        unfixed_token_num=int(os.environ.get("QWEN3_ASR_UNFIXED_TOKEN_NUM", "5")),
        chunk_size_sec=float(os.environ.get("QWEN3_ASR_CHUNK_SIZE_SEC", "2.0")),
    )
    session_id = uuid.uuid4().hex
    now = time.monotonic()
    with _LOCK:
        _cleanup_stale_sessions_locked(now)
        _SESSIONS[session_id] = _StreamingSession(state=state, created_at=now, last_seen=now)
    return {
        "session_id": session_id,
        "elapsed_ms": _elapsed_ms(started),
    }


@app.post("/v1/audio/streaming/chunk")
async def stream_chunk(
    request: Request,
    session_id: str = Query(...),
    audio_format: str = Query(default="pcm_s16le"),
) -> dict[str, object]:
    started = time.monotonic()
    data = await request.body()
    pcm = _decode_audio_bytes(data, audio_format)
    session = _get_session(session_id)
    model = _get_model()

    with _LOCK:
        model.streaming_transcribe(pcm, session.state)
        session.last_seen = time.monotonic()
        text = getattr(session.state, "text", "") or ""
        language = getattr(session.state, "language", "") or ""

    return {
        "session_id": session_id,
        "language": language,
        "text": text,
        "final": False,
        "samples": int(pcm.shape[0]),
        "elapsed_ms": _elapsed_ms(started),
    }


@app.post("/v1/audio/streaming/finish")
def finish_stream(session_id: str = Query(...)) -> dict[str, object]:
    started = time.monotonic()
    session = _get_session(session_id)
    model = _get_model()

    with _LOCK:
        model.finish_streaming_transcribe(session.state)
        text = getattr(session.state, "text", "") or ""
        language = getattr(session.state, "language", "") or ""
        _SESSIONS.pop(session_id, None)

    return {
        "session_id": session_id,
        "language": language,
        "text": text,
        "final": True,
        "elapsed_ms": _elapsed_ms(started),
    }


@app.delete("/v1/audio/streaming/session/{session_id}")
def cancel_stream(session_id: str) -> dict[str, object]:
    with _LOCK:
        existed = _SESSIONS.pop(session_id, None) is not None
    return {"session_id": session_id, "cancelled": existed}


def _get_model() -> Any:
    global _MODEL
    if _MODEL is not None:
        return _MODEL

    from qwen_asr import Qwen3ASRModel

    kwargs: dict[str, object] = {
        "model": _model_path(),
        "gpu_memory_utilization": float(os.environ.get("QWEN3_ASR_GPU_MEMORY_UTILIZATION", "0.8")),
        "max_new_tokens": int(os.environ.get("QWEN3_ASR_STREAM_MAX_NEW_TOKENS", "32")),
    }
    # vLLM 会按模型默认 65536 上下文预留 KV cache；本地 8GB 级显存无法启动。
    # 设备流式 ASR 每次只处理短语音，默认 8192 更适合作为开发机启动基线。
    kwargs["max_model_len"] = int(os.environ.get("QWEN3_ASR_MAX_MODEL_LEN", "8192"))
    tensor_parallel_size = os.environ.get("QWEN3_ASR_TENSOR_PARALLEL_SIZE")
    if tensor_parallel_size:
        kwargs["tensor_parallel_size"] = int(tensor_parallel_size)

    _MODEL = Qwen3ASRModel.LLM(**kwargs)
    return _MODEL


def _get_session(session_id: str) -> _StreamingSession:
    with _LOCK:
        _cleanup_stale_sessions_locked()
        session = _SESSIONS.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="invalid session_id")
    return session


def _cleanup_stale_sessions_locked(now: float | None = None) -> None:
    ttl_s = float(os.environ.get("QWEN3_ASR_STREAM_SESSION_IDLE_TTL_S", str(_DEFAULT_SESSION_IDLE_TTL_S)))
    if ttl_s <= 0:
        return
    current = time.monotonic() if now is None else now
    stale = [session_id for session_id, session in _SESSIONS.items() if current - session.last_seen > ttl_s]
    for session_id in stale:
        _SESSIONS.pop(session_id, None)


def _decode_audio_bytes(data: bytes, audio_format: str) -> np.ndarray:
    if not data:
        return np.zeros((0,), dtype=np.int16)

    normalized = audio_format.strip().lower()
    if normalized == "pcm_s16le":
        if len(data) % 2 != 0:
            raise HTTPException(status_code=400, detail="pcm_s16le byte length must be sample aligned")
        return np.frombuffer(data, dtype="<i2").reshape(-1)
    if normalized == "float32le":
        if len(data) % 4 != 0:
            raise HTTPException(status_code=400, detail="float32le byte length must be sample aligned")
        return np.frombuffer(data, dtype="<f4").reshape(-1)
    raise HTTPException(status_code=400, detail=f"unsupported audio_format: {audio_format}")


def _extract_text(result: object) -> str:
    if isinstance(result, list) and result:
        result = result[0]
    text = getattr(result, "text", None)
    if isinstance(text, str):
        return text.strip()
    if isinstance(result, dict):
        text = result.get("text")
        if isinstance(text, str):
            return text.strip()
    if isinstance(result, str):
        return result.strip()
    return str(result).strip()


def _model_path() -> str:
    return os.environ.get("QWEN3_ASR_MODEL_DIR") or os.environ.get("QWEN3_MODEL_DIR") or "/root/ai/servers/qwen3-asr/models/Qwen3-ASR-0.6B"


def _normalize_language(language: str | None) -> str | None:
    if language is None or not language.strip():
        return None
    aliases = {
        "zh": "Chinese",
        "zh-cn": "Chinese",
        "cn": "Chinese",
        "chinese": "Chinese",
        "en": "English",
        "english": "English",
    }
    return aliases.get(language.strip().lower(), language.strip())


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


if __name__ == "__main__":
    uvicorn.run(
        app,
        host=os.environ.get("QWEN3_ASR_HOST", "0.0.0.0"),
        port=int(os.environ.get("QWEN3_ASR_STREAM_PORT", os.environ.get("QWEN3_ASR_PORT", "8002"))),
    )
