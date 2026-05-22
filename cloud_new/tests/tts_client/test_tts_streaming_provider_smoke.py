from __future__ import annotations

import json
import io
import tempfile
import threading
import time
import unittest
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cloud_new.tests.tts_client.tts_streaming_provider_smoke import (
    HttpAudioProbeRequest,
    StreamingProbeError,
    audio_format_summary,
    build_gpt_sovits_v2_probe_request,
    probe_http_audio_stream,
    write_probe_record,
)


class TtsStreamingProviderSmokeTests(unittest.TestCase):
    def test_probe_records_delayed_audio_chunks(self) -> None:
        with _StreamingAudioServer() as server:
            result = probe_http_audio_stream(
                HttpAudioProbeRequest(
                    provider="fake_tts",
                    endpoint=server.base_url,
                    request_params={"case": "delayed_chunks"},
                    body=b"{}",
                    headers={"Content-Type": "application/json"},
                    return_format="raw",
                ),
                read_size=4,
            )

        self.assertEqual(result.provider, "fake_tts")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.bytes_len, 8)
        self.assertGreaterEqual(result.chunk_count, 2)
        self.assertIsNotNone(result.first_chunk_ms)
        self.assertGreater(result.total_ms, result.first_chunk_ms or 0)
        self.assertEqual(result.audio_bytes, b"pcm0pcm1")

    def test_probe_rejects_empty_success_response(self) -> None:
        with _StreamingAudioServer() as server:
            with self.assertRaises(StreamingProbeError):
                probe_http_audio_stream(
                    HttpAudioProbeRequest(
                        provider="fake_tts",
                        endpoint=server.base_url + "/empty",
                        request_params={"case": "empty"},
                        body=b"{}",
                        headers={"Content-Type": "application/json"},
                        return_format="raw",
                    ),
                    read_size=4,
                )

    def test_gpt_sovits_v2_probe_request_keeps_streaming_parameters(self) -> None:
        request_obj = build_gpt_sovits_v2_probe_request(
            endpoint="http://127.0.0.1:9881/tts",
            text="你好，我是像素魂。",
            ref_audio_path="/mnt/d/voice.wav",
            prompt_text="你好，小智。",
            streaming_mode=3,
            media_type="raw",
        )

        payload = json.loads(request_obj.body)
        self.assertEqual(request_obj.provider, "gpt_sovits_api_v2")
        self.assertEqual(request_obj.return_format, "raw")
        self.assertEqual(request_obj.headers["Content-Type"], "application/json")
        self.assertEqual(payload["text"], "你好，我是像素魂。")
        self.assertEqual(payload["ref_audio_path"], "/mnt/d/voice.wav")
        self.assertEqual(payload["streaming_mode"], 3)
        self.assertEqual(payload["media_type"], "raw")

    def test_audio_format_summary_detects_wav(self) -> None:
        wav_bytes = _make_wav_bytes(sample_rate=24000)

        summary = audio_format_summary(wav_bytes, "wav")

        self.assertEqual(summary["format"], "wav")
        self.assertEqual(summary["sample_rate"], 24000)
        self.assertEqual(summary["channels"], 1)
        self.assertEqual(summary["bits_per_sample"], 16)

    def test_write_probe_record_keeps_audio_as_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            with _StreamingAudioServer() as server:
                result = probe_http_audio_stream(
                    HttpAudioProbeRequest(
                        provider="fake_tts",
                        endpoint=server.base_url,
                        request_params={"case": "record"},
                        body=b"{}",
                        headers={"Content-Type": "application/json"},
                        return_format="raw",
                    ),
                    read_size=4,
                )

            case_path = write_probe_record(result, Path(temp_dir), case_id="fake_raw")

            payload = json.loads(case_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["provider"], "fake_tts")
            self.assertEqual(payload["chunk_count"], result.chunk_count)
            self.assertEqual(payload["audio_artifact"], "artifacts/fake_raw.raw")
            self.assertNotIn("audio_bytes", payload)
            self.assertEqual((Path(temp_dir) / payload["audio_artifact"]).read_bytes(), b"pcm0pcm1")


class _StreamingAudioServer:
    def __enter__(self) -> "_StreamingAudioServer":
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _StreamingAudioHandler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=1)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/tts"


class _StreamingAudioHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.path.endswith("/empty"):
            return
        self.wfile.write(b"pcm0")
        self.wfile.flush()
        time.sleep(0.03)
        self.wfile.write(b"pcm1")
        self.wfile.flush()

    def log_message(self, *_args: object) -> None:
        return


def _make_wav_bytes(*, sample_rate: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(b"\x00\x00" * 24)
    return buffer.getvalue()


if __name__ == "__main__":
    unittest.main()
