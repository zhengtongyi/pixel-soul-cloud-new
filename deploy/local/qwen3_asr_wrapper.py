from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, UploadFile


app = FastAPI(title="Pixel Soul Qwen3-ASR Wrapper")
_PIPELINE: Any | None = None


@app.on_event("startup")
def load_model_on_startup() -> None:
    # 启动期完成模型加载，避免 /health 在模型不可推理时误报 ready。
    _get_model()


@app.get("/health")
def health() -> dict[str, object]:
    model_path = _model_path()
    return {"ok": _PIPELINE is not None, "model_path": model_path}


@app.post("/v1/audio/transcriptions")
async def transcribe(
    file: UploadFile = File(...),
    language: str | None = Form(default=None),
) -> dict[str, object]:
    started_at = time.monotonic()
    suffix = Path(file.filename or "audio.wav").suffix or ".wav"

    # 阶段 1/3：落盘临时音频，避免不同 ASR 库对 file-like 对象支持不一致。
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temp_file:
        audio_path = Path(temp_file.name)
        content = await file.read()
        temp_file.write(content)

    try:
        # 阶段 2/3：懒加载模型，启动进程不立即占满显存，首个请求完成真实初始化。
        model = _get_model()
        result = _transcribe_with_model(model, audio_path, language)
    except Exception as exc:  # pragma: no cover - depends on local model/runtime
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    finally:
        audio_path.unlink(missing_ok=True)

    # 阶段 3/3：只返回 cloud_new 客户端需要的最小 OpenAI 风格字段。
    text = _extract_text(result)
    return {
        "text": text,
        "language": language,
        "bytes_len": len(content),
        "elapsed_ms": int((time.monotonic() - started_at) * 1000),
    }


def _get_model() -> Any:
    global _PIPELINE
    if _PIPELINE is not None:
        return _PIPELINE

    import torch
    from qwen_asr import Qwen3ASRModel

    model_path = _model_path()
    device_map = os.environ.get("QWEN3_ASR_DEVICE_MAP")
    if device_map is None:
        device_map = "cuda:0" if torch.cuda.is_available() else "cpu"
    _PIPELINE = Qwen3ASRModel.from_pretrained(
        model_path,
        dtype=_torch_dtype(torch, os.environ.get("QWEN3_ASR_DTYPE", "bfloat16")),
        device_map=device_map,
        max_inference_batch_size=int(os.environ.get("QWEN3_ASR_MAX_BATCH_SIZE", "1")),
        max_new_tokens=int(os.environ.get("QWEN3_ASR_MAX_NEW_TOKENS", "256")),
    )
    return _PIPELINE


def _model_path() -> str:
    return os.environ.get("QWEN3_ASR_MODEL_DIR") or os.environ.get("QWEN3_MODEL_DIR") or "/root/ai/servers/qwen3-asr/models/Qwen3-ASR-0.6B"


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


def _transcribe_with_model(model: Any, audio_path: Path, language: str | None) -> object:
    normalized_language = _normalize_language(language)
    audio = str(audio_path)
    attempts = [
        lambda: model.transcribe(audio=audio, language=normalized_language),
        lambda: model.transcribe(audio),
        lambda: model.transcribe([audio], language=normalized_language),
        lambda: model.transcribe([audio]),
    ]
    last_error: TypeError | None = None
    for attempt in attempts:
        try:
            return attempt()
        except TypeError as exc:
            last_error = exc
    assert last_error is not None
    raise last_error


def _normalize_language(language: str | None) -> str | None:
    if language is None or not language.strip():
        return None
    aliases = {
        "zh": "Chinese",
        "cn": "Chinese",
        "chinese": "Chinese",
        "en": "English",
        "english": "English",
    }
    return aliases.get(language.strip().lower(), language.strip())


def _torch_dtype(torch: Any, value: str) -> Any:
    if value == "float16":
        return torch.float16
    if value == "float32":
        return torch.float32
    return torch.bfloat16
