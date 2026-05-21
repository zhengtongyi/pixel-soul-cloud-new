from __future__ import annotations

import os
import tempfile
import time
import wave
from pathlib import Path
from typing import Any, Iterable

import numpy as np
from fastapi import FastAPI, File, Form, HTTPException, Response, UploadFile


app = FastAPI(title="Pixel Soul CosyVoice Wrapper")
_COSYVOICE: Any | None = None


@app.on_event("startup")
def load_model_on_startup() -> None:
    # 启动期完成模型加载，避免 /health 在模型不可推理时误报 ready。
    _get_cosyvoice()


@app.get("/health")
def health() -> dict[str, object]:
    model_path = _model_path()
    return {"ok": _COSYVOICE is not None, "model_path": model_path}


@app.post("/v1/audio/speech")
async def speech(
    text: str = Form(...),
    prompt_text: str | None = Form(default=None),
    prompt_wav: UploadFile | None = File(default=None),
) -> Response:
    started_at = time.monotonic()
    prompt_wav_path: Path | None = None

    # 阶段 1/3：可选复刻音色 prompt 落盘；无 prompt 时走模型默认音色。
    if prompt_wav is not None:
        suffix = Path(prompt_wav.filename or "prompt.wav").suffix or ".wav"
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temp_file:
            prompt_wav_path = Path(temp_file.name)
            temp_file.write(await prompt_wav.read())

    try:
        # 阶段 2/3：调用 CosyVoice 原生推理，统一转成 wav bytes 返回。
        cosyvoice = _get_cosyvoice()
        wav_bytes, sample_rate = _synthesize(cosyvoice, text.strip(), prompt_text, prompt_wav_path)
    except Exception as exc:  # pragma: no cover - depends on local model/runtime
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    finally:
        if prompt_wav_path is not None:
            prompt_wav_path.unlink(missing_ok=True)

    # 阶段 3/3：补充 header，便于 gateway 记录 provider 耗时和采样率。
    headers = {
        "X-Elapsed-Ms": str(int((time.monotonic() - started_at) * 1000)),
        "X-Sample-Rate": str(sample_rate),
    }
    return Response(content=wav_bytes, media_type="audio/wav", headers=headers)


def _get_cosyvoice() -> Any:
    global _COSYVOICE
    if _COSYVOICE is not None:
        return _COSYVOICE

    from cosyvoice.cli.cosyvoice import AutoModel

    model_path = _model_path()
    _COSYVOICE = AutoModel(model_dir=model_path)
    return _COSYVOICE


def _synthesize(cosyvoice: Any, text: str, prompt_text: str | None, prompt_wav_path: Path | None) -> tuple[bytes, int]:
    if not text:
        raise ValueError("text is required")
    if prompt_wav_path is None:
        raise ValueError("prompt_wav is required for CosyVoice zero-shot")

    pcm_chunks = []
    for item in cosyvoice.inference_zero_shot(text, _cosyvoice3_prompt(prompt_text), str(prompt_wav_path)):
        pcm_chunks.append((item["tts_speech"].numpy() * (2**15)).astype(np.int16).tobytes())
    sample_rate = int(getattr(cosyvoice, "sample_rate", 22050))
    return _wav_bytes(pcm_chunks, sample_rate), sample_rate


def _cosyvoice3_prompt(prompt_text: str | None) -> str:
    prefix = "You are a helpful assistant.<|endofprompt|>"
    text = (prompt_text or "").strip()
    if not text:
        text = prefix + "希望你以后能够做的比我还好呦。"
    if "<|endofprompt|>" in text:
        return text
    return prefix + text


def _wav_bytes(chunks: Iterable[bytes], sample_rate: int) -> bytes:
    import io

    pcm = b"".join(chunks)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return buffer.getvalue()


def _model_path() -> str:
    return os.environ.get("COSYVOICE_MODEL_DIR") or "/root/ai/servers/cosyvoice/models/Fun-CosyVoice3-0.5B-2512"
