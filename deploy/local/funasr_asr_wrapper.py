from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, UploadFile


app = FastAPI(title="Pixel Soul Fun-ASR Wrapper")
_MODEL: Any | None = None
_LOG = logging.getLogger("uvicorn.error")


@app.on_event("startup")
def load_model_on_startup() -> None:
    _get_model()


@app.get("/health")
def health() -> dict[str, object]:
    return {"ok": _MODEL is not None, "model_path": _model_path(), "device": _device()}


@app.post("/v1/audio/transcriptions")
async def transcribe(
    file: UploadFile = File(...),
    model: str | None = Form(default=None),
    language: str | None = Form(default=None),
) -> dict[str, object]:
    started_at = time.monotonic()
    suffix = Path(file.filename or "audio.wav").suffix or ".wav"
    content = await file.read()
    request_model = model or _model_name()
    normalized_language = _normalize_language(language)
    _LOG.info(
        "funasr transcribe start filename=%s bytes_len=%s model=%s language=%s",
        file.filename or "",
        len(content),
        request_model,
        normalized_language or "",
    )

    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temp_file:
        audio_path = Path(temp_file.name)
        temp_file.write(content)

    try:
        result = _transcribe_with_model(_get_model(), audio_path, normalized_language)
    except Exception as exc:  # pragma: no cover - depends on local model/runtime
        _LOG.exception(
            "funasr transcribe failed filename=%s bytes_len=%s elapsed_ms=%s",
            file.filename or "",
            len(content),
            int((time.monotonic() - started_at) * 1000),
        )
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    finally:
        audio_path.unlink(missing_ok=True)

    text = _extract_text(result)
    elapsed_ms = int((time.monotonic() - started_at) * 1000)
    _LOG.info(
        "funasr transcribe done filename=%s bytes_len=%s elapsed_ms=%s text_len=%s text_json=%s",
        file.filename or "",
        len(content),
        elapsed_ms,
        len(text),
        json.dumps(text, ensure_ascii=True),
    )
    return {
        "text": text,
        "model": request_model,
        "language": normalized_language,
        "bytes_len": len(content),
        "elapsed_ms": elapsed_ms,
        "raw_result": result,
    }


def _get_model() -> Any:
    global _MODEL
    if _MODEL is not None:
        return _MODEL

    from funasr import AutoModel

    kwargs: dict[str, object] = {
        "model": _model_path(),
        "trust_remote_code": True,
        "device": _device(),
        "disable_update": _env_enabled("FUNASR_DISABLE_UPDATE", True),
    }
    remote_code = os.environ.get("FUNASR_REMOTE_CODE")
    if remote_code:
        kwargs["remote_code"] = remote_code
    if _env_enabled("FUNASR_ENABLE_VAD", False):
        kwargs["vad_model"] = os.environ.get("FUNASR_VAD_MODEL", "fsmn-vad")
        kwargs["vad_kwargs"] = {"max_single_segment_time": int(os.environ.get("FUNASR_MAX_SINGLE_SEGMENT_TIME", "30000"))}

    _MODEL = AutoModel(**kwargs)
    return _MODEL


def _transcribe_with_model(model: Any, audio_path: Path, language: str | None) -> object:
    return model.generate(
        input=[str(audio_path)],
        cache={},
        batch_size=1,
        language=_normalize_language(language),
        itn=_env_enabled("FUNASR_ITN", True),
    )


def _extract_text(result: object) -> str:
    if isinstance(result, list):
        parts = [_extract_text(item) for item in result]
        return "".join(part for part in parts if part).strip()
    if isinstance(result, dict):
        text = result.get("text")
        return text.strip() if isinstance(text, str) else ""
    if isinstance(result, str):
        return result.strip()
    text = getattr(result, "text", None)
    if isinstance(text, str):
        return text.strip()
    return str(result).strip()


def _normalize_language(language: str | None) -> str | None:
    if language is None or not language.strip():
        return None
    aliases = {
        "zh": "zh",
        "zh-cn": "zh",
        "cn": "zh",
        "chinese": "zh",
        "en": "en",
        "english": "en",
        "ja": "ja",
        "jp": "ja",
        "japanese": "ja",
    }
    return aliases.get(language.strip().lower(), language.strip())


def _model_path() -> str:
    return os.environ.get("FUNASR_MODEL_DIR") or "/root/ai/servers/Fun-ASR/models"


def _model_name() -> str:
    return os.environ.get("FUNASR_MODEL") or "fun-asr-nano"


def _device() -> str:
    return os.environ.get("FUNASR_DEVICE") or "cuda:0"


def _env_enabled(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}
