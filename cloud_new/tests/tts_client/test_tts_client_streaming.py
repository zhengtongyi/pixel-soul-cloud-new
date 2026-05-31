from __future__ import annotations

import asyncio
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from cloud_new.clients.tts_client import (
    CosyVoiceVoicePreset,
    GptSovitsVoicePreset,
    TtsClientConfig,
    TtsOutputConfig,
    TtsProviderError,
    TtsRequest,
    TtsVoiceConfig,
    create_tts_client,
)


class TtsClientStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_cosyvoice_streams_raw_chunks_from_tts_endpoint(self) -> None:
        with _GptSovitsStreamingServer([b"pcm0", b"pcm1"], delay_after_first_s=0.25) as server:
            client = create_tts_client(
                TtsClientConfig(
                    provider="cosyvoice_api",
                    url=server.base_url,
                    endpoint_path="/tts",
                    provider_mode="streaming",
                    default_voice_id="voice0",
                    default_text_language="zh",
                    voices={
                        "voice0": CosyVoiceVoicePreset(
                            voice_id="voice0",
                            prompt_audio_path="/mnt/d/voice0.wav",
                            prompt_text="你好，小智",
                            speaker="小智",
                        )
                    },
                )
            )
            try:
                stream = client.stream_synthesize(
                    TtsRequest(
                        text="  你好，我是像素魂。 ",
                        voice=TtsVoiceConfig(language=None),
                        output=TtsOutputConfig(mode="bytes", preferred_format="raw"),
                        trace_id="stream-test",
                    )
                )

                first = await asyncio.wait_for(anext(stream), timeout=0.2)
                rest = [chunk async for chunk in stream]
            finally:
                await client.close()

        chunks = [first, *rest]
        self.assertEqual([chunk.bytes_data for chunk in chunks], [b"pcm0", b"pcm1"])
        self.assertEqual(chunks[0].format, "raw")

        self.assertEqual(server.paths, ["/tts"])
        payload = server.payloads[0]
        self.assertEqual(payload["text"], "你好，我是像素魂。")
        self.assertEqual(payload["text_lang"], "zh")
        self.assertEqual(payload["prompt_audio_path"], "/mnt/d/voice0.wav")
        self.assertEqual(payload["prompt_text"], "你好，小智")
        self.assertEqual(payload["speaker"], "小智")
        self.assertEqual(payload["stream"], True)
        self.assertEqual(payload["format"], "raw")

    async def test_gpt_sovits_streams_v2_raw_chunks_from_tts_endpoint(self) -> None:
        with _GptSovitsStreamingServer([b"pcm0", b"pcm1"], delay_after_first_s=0.25) as server:
            client = create_tts_client(
                TtsClientConfig(
                    provider="gpt_sovits_api",
                    url=server.base_url,
                    default_voice_id="voice0",
                    default_text_language="zh",
                    voices={
                        "voice0": GptSovitsVoicePreset(
                            voice_id="voice0",
                            refer_wav_path="/mnt/d/voice0.wav",
                            prompt_text="你好，小智",
                            prompt_language="zh",
                        )
                    },
                )
            )
            try:
                stream = client.stream_synthesize(
                    TtsRequest(
                        text="  你好，我是像素魂。 ",
                        voice=TtsVoiceConfig(language=None),
                        output=TtsOutputConfig(mode="bytes", preferred_format="raw"),
                        trace_id="stream-test",
                    )
                )

                first = await asyncio.wait_for(anext(stream), timeout=0.2)
                rest = [chunk async for chunk in stream]
            finally:
                await client.close()

        chunks = [first, *rest]
        self.assertEqual([chunk.bytes_data for chunk in chunks], [b"pcm0", b"pcm1"])
        self.assertEqual(chunks[0].format, "pcm_s16le")
        self.assertEqual(chunks[0].sample_rate, 32000)
        self.assertEqual(chunks[0].channels, 1)
        self.assertEqual(chunks[0].bit_depth, 16)

        self.assertEqual(server.paths, ["/tts"])
        payload = server.payloads[0]
        self.assertEqual(payload["text"], "你好，我是像素魂。")
        self.assertEqual(payload["text_lang"], "zh")
        self.assertEqual(payload["ref_audio_path"], "/mnt/d/voice0.wav")
        self.assertEqual(payload["prompt_text"], "你好，小智")
        self.assertEqual(payload["prompt_lang"], "zh")
        self.assertEqual(payload["streaming_mode"], 3)
        self.assertEqual(payload["media_type"], "raw")

    async def test_gpt_sovits_stream_rejects_json_success_response(self) -> None:
        with _GptSovitsStreamingServer([], json_payload={"message": "not audio"}) as server:
            client = create_tts_client(
                TtsClientConfig(
                    provider="gpt_sovits_api",
                    url=server.base_url,
                    default_voice_id="voice0",
                    voices={
                        "voice0": GptSovitsVoicePreset(
                            voice_id="voice0",
                            refer_wav_path="/mnt/d/voice0.wav",
                            prompt_text="你好，小智",
                        )
                    },
                )
            )
            try:
                with self.assertRaises(TtsProviderError) as caught:
                    [chunk async for chunk in client.stream_synthesize(TtsRequest(text="你好"))]
            finally:
                await client.close()

        self.assertEqual(server.paths, ["/tts"])
        self.assertIn("JSON instead of audio", str(caught.exception))


class _GptSovitsStreamingServer:
    def __init__(
        self,
        chunks: list[bytes],
        *,
        delay_after_first_s: float = 0,
        json_payload: dict[str, Any] | None = None,
    ) -> None:
        self.chunks = chunks
        self.delay_after_first_s = delay_after_first_s
        self.json_payload = json_payload
        self.payloads: list[dict[str, Any]] = []
        self.paths: list[str] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> _GptSovitsStreamingServer:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                owner.paths.append(self.path)
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                owner.payloads.append(json.loads(body.decode("utf-8")))
                if self.path != "/tts":
                    self.send_error(404)
                    return
                if owner.json_payload is not None:
                    data = json.dumps(owner.json_payload, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                for index, chunk in enumerate(owner.chunks):
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    if index == 0 and owner.delay_after_first_s > 0:
                        time.sleep(owner.delay_after_first_s)

            def log_message(self, *_args: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        assert self._server is not None
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=1)


if __name__ == "__main__":
    unittest.main()
