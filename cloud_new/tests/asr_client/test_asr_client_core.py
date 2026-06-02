from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib import parse

from cloud_new.clients.asr_client import (
    ASR_CLIENT_CLOSED,
    ASR_INPUT_EMPTY,
    ASR_PROVIDER_BUSY,
    ASR_PROVIDER_ERROR,
    ASR_UNSUPPORTED_PROVIDER,
    AsrAudioMetadata,
    AsrClientConfig,
    AsrInputError,
    AsrProviderError,
    AsrRequest,
    FunAsrApiAsrClient,
    Qwen3ApiAsrClient,
    Qwen3LocalAsrClient,
    Qwen3LocalAsrConfig,
    Qwen3StreamingApiAsrClient,
    Qwen3StreamingApiAsrConfig,
    create_asr_client,
)
from cloud_new.clients.asr_client.config import load_asr_client_config
from cloud_new.tests.asr_client.asr_test_recorder import AsrTestRecorder, now_ms


def _pcm_bytes(ms: int = 100) -> bytes:
    samples = int(16000 * ms / 1000)
    return b"\x00\x00" * samples


def _metadata(
    *,
    audio_format: str = "pcm_s16le",
    sample_rate: int = 16000,
    channels: int = 1,
    bits_per_sample: int = 16,
    bytes_len: int | None = None,
) -> AsrAudioMetadata:
    pcm_len = len(_pcm_bytes()) if bytes_len is None else bytes_len
    return AsrAudioMetadata(
        audio_format=audio_format,
        sample_rate=sample_rate,
        channels=channels,
        bits_per_sample=bits_per_sample,
        duration_ms=100,
        bytes_len=pcm_len,
    )


def _request(trace_id: str, pcm: bytes | None = None) -> AsrRequest:
    payload = pcm or _pcm_bytes()
    return AsrRequest(metadata=_metadata(bytes_len=len(payload)), audio_bytes=payload, trace_id=trace_id)


class SequenceLocalTestModel:
    def __init__(self, *, sleep_s: float = 0.0) -> None:
        self.sleep_s = sleep_s
        self.active_count = 0
        self.max_active_count = 0
        self.calls = 0
        self.sample_rates: list[int] = []
        self._lock = threading.Lock()

    def transcribe(self, *, audio: Any, language: str | None) -> list[dict[str, str]]:
        with self._lock:
            self.active_count += 1
            self.max_active_count = max(self.max_active_count, self.active_count)
            self.calls += 1
            call_no = self.calls
            self.sample_rates.append(audio[1])
        try:
            if self.sleep_s:
                time.sleep(self.sleep_s)
            return [{"text": f"local test text {call_no}"}]
        finally:
            with self._lock:
                self.active_count -= 1


class BlockingLocalTestModel:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = 0
        self._lock = threading.Lock()

    def transcribe(self, *, audio: Any, language: str | None) -> list[dict[str, str]]:
        with self._lock:
            self.calls += 1
            call_no = self.calls
        self.started.set()
        self.release.wait(timeout=5)
        return [{"text": f"blocked local test text {call_no}"}]


class AsrClientCoreTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.recorder = AsrTestRecorder()
        cls.total = 0
        cls.passed = 0
        cls.failed = 0
        cls.skipped = 0

    @classmethod
    def tearDownClass(cls) -> None:
        cls.recorder.finalize(
            total=cls.total,
            passed=cls.passed,
            failed=cls.failed,
            skipped=cls.skipped,
            real_provider_enabled=False,
            providers_tested=["qwen3_local_test_model"],
        )

    async def test_asr_request_validation(self) -> None:
        case_id = "test_asr_request_validation"
        type(self).total += 1
        started_at_ms = now_ms()
        self.recorder.event(case_id, "case_started")
        pcm = _pcm_bytes()
        metadata = _metadata(bytes_len=len(pcm))
        client = _client_with_model(SequenceLocalTestModel())

        try:
            with self.assertRaises(AsrInputError) as empty_ctx:
                await client.transcribe(AsrRequest(metadata=metadata))
            self.assertEqual(empty_ctx.exception.code, ASR_INPUT_EMPTY)

            with tempfile.NamedTemporaryFile(suffix=".pcm", delete=False) as file_obj:
                file_obj.write(pcm)
                path = Path(file_obj.name)
            self.addAsyncCleanup(_unlink_path, path)

            with self.assertRaises(AsrInputError) as both_ctx:
                await client.transcribe(AsrRequest(metadata=metadata, audio_path=str(path), audio_bytes=pcm))
            self.assertEqual(both_ctx.exception.code, ASR_INPUT_EMPTY)

            bytes_result = await client.transcribe(AsrRequest(metadata=metadata, audio_bytes=pcm))
            self.assertEqual(bytes_result.transcript, "local test text 1")

            path_result = await client.transcribe(AsrRequest(metadata=metadata, audio_path=str(path)))
            self.assertEqual(path_result.transcript, "local test text 2")

            pcm_24k = b"\x00\x00" * 2400
            metadata_24k = _metadata(sample_rate=24000, bytes_len=len(pcm_24k))
            result_24k = await client.transcribe(AsrRequest(metadata=metadata_24k, audio_bytes=pcm_24k))
            self.assertEqual(result_24k.transcript, "local test text 3")
            self.assertEqual(client._model.sample_rates[-1], 24000)
        finally:
            await client.close()
        ended_at_ms = now_ms()
        type(self).passed += 1
        self.recorder.record_timing(
            {
                "case_id": case_id,
                "provider": "qwen3_local_test_model",
                "latency_ms": ended_at_ms - started_at_ms,
                "queue_wait_ms": None,
                "model_load_ms": None,
                "audio_prepare_ms": None,
                "infer_latency_ms": None,
            }
        )
        self.recorder.write_case(
            case_id,
            _case_payload(
                case_id=case_id,
                provider="qwen3_local_test_model",
                mode="validation",
                started_at_ms=started_at_ms,
                ended_at_ms=ended_at_ms,
                assertions=[
                    "missing_source_rejected",
                    "dual_source_rejected",
                    "audio_bytes_source_accepted",
                    "audio_path_source_accepted",
                    "pcm_24khz_source_accepted",
                ],
                errors=[
                    {"scenario": "missing_source", "code": empty_ctx.exception.code},
                    {"scenario": "dual_source", "code": both_ctx.exception.code},
                ],
            ),
        )
        self.recorder.event(case_id, "case_finished", result="passed")

    async def test_asr_factory(self) -> None:
        case_id = "test_asr_factory"
        type(self).total += 1
        started_at_ms = now_ms()
        self.recorder.event(case_id, "case_started")
        default_client = create_asr_client(None)
        self.assertIsInstance(default_client, Qwen3ApiAsrClient)
        await default_client.close()

        with self.assertRaises(AsrInputError) as unknown_ctx:
            create_asr_client(AsrClientConfig(provider="unknown"))
        self.assertEqual(unknown_ctx.exception.code, ASR_UNSUPPORTED_PROVIDER)

        with self.assertRaises(AsrInputError):
            create_asr_client(AsrClientConfig(provider="qwen3_local"))

        local_model = SequenceLocalTestModel()
        with _patched_load_model(local_model) as patch_state:
            client = create_asr_client(AsrClientConfig(provider="qwen3_local", model_path="local-test-model"))
        self.assertIsInstance(client, Qwen3LocalAsrClient)
        self.assertEqual(patch_state["call_count"], 1)
        await client.close()
        ended_at_ms = now_ms()
        type(self).passed += 1
        self.recorder.record_local_test_call(
            {
                "case_id": case_id,
                "provider": "qwen3_local_test_model",
                "model_load_count": patch_state["call_count"],
                "default_provider": default_client.provider,
                "unknown_provider_error_code": unknown_ctx.exception.code,
            }
        )
        self.recorder.record_timing(
            {
                "case_id": case_id,
                "provider": "factory",
                "latency_ms": ended_at_ms - started_at_ms,
                "queue_wait_ms": None,
                "model_load_ms": client.model_load_ms,
                "audio_prepare_ms": None,
                "infer_latency_ms": None,
            }
        )
        self.recorder.write_case(
            case_id,
            _case_payload(
                case_id=case_id,
                provider="factory",
                mode="config",
                started_at_ms=started_at_ms,
                ended_at_ms=ended_at_ms,
                assertions=[
                    "default_provider_is_qwen3_api",
                    "unknown_provider_rejected",
                    "qwen3_local_requires_model_path",
                    "qwen3_local_loads_on_create",
                ],
                errors=[{"scenario": "unknown_provider", "code": unknown_ctx.exception.code}],
            ),
        )
        self.recorder.event(case_id, "case_finished", result="passed")

    async def test_qwen3_local_queue(self) -> None:
        case_id = "test_qwen3_local_queue"
        type(self).total += 1
        started_at_ms = now_ms()
        self.recorder.event(case_id, "case_started")
        local_model = SequenceLocalTestModel(sleep_s=0.05)
        with _patched_load_model(local_model):
            client = Qwen3LocalAsrClient(Qwen3LocalAsrConfig(model_path="local-test-model", max_queue_size=3))

        try:
            tasks = [
                asyncio.create_task(client.transcribe(_request(f"queue_{index}")))
                for index in range(1, 4)
            ]
            results = await asyncio.gather(*tasks)
            self.assertEqual(local_model.max_active_count, 1)
            self.assertEqual([result.transcript for result in results], [
                "local test text 1",
                "local test text 2",
                "local test text 3",
            ])
            self.assertEqual(
                [result.provider_info.raw["trace_id"] for result in results],
                ["queue_1", "queue_2", "queue_3"],
            )
        finally:
            await client.close()

        blocking_model = BlockingLocalTestModel()
        with _patched_load_model(blocking_model):
            busy_client = Qwen3LocalAsrClient(Qwen3LocalAsrConfig(model_path="local-test-model", max_queue_size=1))

        first_task = asyncio.create_task(busy_client.transcribe(_request("busy_1")))
        try:
            await asyncio.to_thread(blocking_model.started.wait, 2)
            second_task = asyncio.create_task(busy_client.transcribe(_request("busy_2")))
            await asyncio.sleep(0.01)
            with self.assertRaises(AsrProviderError) as busy_ctx:
                await busy_client.transcribe(_request("busy_3"))
            self.assertEqual(busy_ctx.exception.code, ASR_PROVIDER_BUSY)
            self.recorder.event(case_id, "asr_queue_full", provider="qwen3_local", code=busy_ctx.exception.code)
        finally:
            blocking_model.release.set()
            await asyncio.gather(first_task, second_task, return_exceptions=True)
            await busy_client.close()
        ended_at_ms = now_ms()
        type(self).passed += 1
        self.recorder.record_local_test_call(
            {
                "case_id": case_id,
                "provider": "qwen3_local_test_model",
                "max_active_count": local_model.max_active_count,
                "transcripts": [result.transcript for result in results],
                "trace_ids": [result.provider_info.raw["trace_id"] for result in results],
                "queue_full_error_code": busy_ctx.exception.code,
            }
        )
        self.recorder.record_timing(
            {
                "case_id": case_id,
                "provider": "qwen3_local_test_model",
                "latency_ms": ended_at_ms - started_at_ms,
                "queue_wait_ms": max(result.provider_info.raw["queue_wait_ms"] for result in results),
                "model_load_ms": max(result.provider_info.raw["model_load_ms"] for result in results),
                "audio_prepare_ms": max(result.provider_info.raw["audio_prepare_ms"] for result in results),
                "infer_latency_ms": max(result.provider_info.raw["infer_latency_ms"] for result in results),
            }
        )
        self.recorder.write_case(
            case_id,
            _case_payload(
                case_id=case_id,
                provider="qwen3_local_test_model",
                mode="local_test_model",
                started_at_ms=started_at_ms,
                ended_at_ms=ended_at_ms,
                assertions=[
                    "model_calls_are_serial",
                    "requests_complete_in_queue_order",
                    "independent_transcript_and_trace_id",
                    "queue_full_returns_busy",
                ],
                errors=[{"scenario": "queue_full", "code": busy_ctx.exception.code}],
                extra={
                    "max_active_count": local_model.max_active_count,
                    "transcripts": [result.transcript for result in results],
                },
            ),
        )
        self.recorder.event(case_id, "case_finished", result="passed")

    async def test_qwen3_local_cancel_close(self) -> None:
        case_id = "test_qwen3_local_cancel_close"
        type(self).total += 1
        started_at_ms = now_ms()
        self.recorder.event(case_id, "case_started")
        blocking_model = BlockingLocalTestModel()
        with _patched_load_model(blocking_model):
            client = Qwen3LocalAsrClient(Qwen3LocalAsrConfig(model_path="local-test-model", max_queue_size=2))

        first_task = asyncio.create_task(client.transcribe(_request("cancel_1")))
        try:
            await asyncio.to_thread(blocking_model.started.wait, 2)
            queued_task = asyncio.create_task(client.transcribe(_request("cancel_2")))
            await asyncio.sleep(0.01)
            queued_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await queued_task
            self.recorder.event(case_id, "asr_job_cancelled", trace_id="cancel_2")

            blocking_model.release.set()
            first_result = await first_task
            await asyncio.sleep(0.01)
            self.assertEqual(first_result.transcript, "blocked local test text 1")
            self.assertEqual(blocking_model.calls, 1)

            await client.close(drain=True)
            self.assertIsNotNone(client._worker_task)
            self.assertTrue(client._worker_task.done())

            with self.assertRaises(AsrProviderError) as closed_ctx:
                await client.transcribe(_request("closed_1"))
            self.assertEqual(closed_ctx.exception.code, ASR_CLIENT_CLOSED)
            self.recorder.event(case_id, "asr_client_closed", code=closed_ctx.exception.code)
        finally:
            blocking_model.release.set()
            await asyncio.gather(first_task, return_exceptions=True)
            await client.close(drain=False)
        ended_at_ms = now_ms()
        type(self).passed += 1
        self.recorder.record_local_test_call(
            {
                "case_id": case_id,
                "provider": "qwen3_local_test_model",
                "cancelled_trace_id": "cancel_2",
                "model_calls": blocking_model.calls,
                "closed_error_code": closed_ctx.exception.code,
            }
        )
        self.recorder.record_timing(
            {
                "case_id": case_id,
                "provider": "qwen3_local_test_model",
                "latency_ms": ended_at_ms - started_at_ms,
                "queue_wait_ms": first_result.provider_info.raw["queue_wait_ms"],
                "model_load_ms": first_result.provider_info.raw["model_load_ms"],
                "audio_prepare_ms": first_result.provider_info.raw["audio_prepare_ms"],
                "infer_latency_ms": first_result.provider_info.raw["infer_latency_ms"],
            }
        )
        self.recorder.write_case(
            case_id,
            _case_payload(
                case_id=case_id,
                provider="qwen3_local_test_model",
                mode="local_test_model",
                started_at_ms=started_at_ms,
                ended_at_ms=ended_at_ms,
                assertions=[
                    "queued_task_cancelled",
                    "worker_skips_cancelled_job",
                    "close_stops_worker",
                    "transcribe_after_close_rejected",
                ],
                errors=[{"scenario": "after_close", "code": closed_ctx.exception.code}],
                extra={"model_calls": blocking_model.calls},
            ),
        )
        self.recorder.event(case_id, "case_finished", result="passed")


class AsrClientConfigTests(unittest.TestCase):
    def test_load_asr_client_config_example(self) -> None:
        config = load_asr_client_config()
        self.assertEqual(config.provider, "qwen3_api")
        self.assertEqual(config.model, "Qwen3-ASR")
        self.assertIsNone(config.language)
        self.assertFalse(config.streaming_enabled)

    def test_load_asr_client_config_reads_streaming_enabled(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as file_obj:
            json.dump(
                {
                    "default_provider": "qwen3_api",
                    "providers": {
                        "qwen3_api": {
                            "url": "http://127.0.0.1:8001",
                            "streaming_enabled": True,
                        }
                    },
                },
                file_obj,
            )
            path = Path(file_obj.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))

        config = load_asr_client_config(path)

        self.assertTrue(config.streaming_enabled)


class Qwen3ApiAsrClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_qwen3_api_posts_wav_and_parses_result(self) -> None:
        with _Qwen3ApiMockServer() as server:
            client = create_asr_client(
                AsrClientConfig(
                    provider="qwen3_api",
                    url=server.base_url,
                    model="Qwen3-ASR-test",
                    max_queue_size=1,
                    timeout_s=5,
                )
            )
            try:
                pcm = _pcm_bytes(ms=120)
                result = await client.transcribe(
                    AsrRequest(
                        metadata=_metadata(bytes_len=len(pcm)),
                        audio_bytes=pcm,
                        trace_id="qwen3-api-test",
                    )
                )
            finally:
                await client.close()

        self.assertEqual(result.transcript, "api test text")
        self.assertEqual(result.provider_info.provider, "qwen3_api")
        self.assertEqual(result.provider_info.model, "Qwen3-ASR-test")
        self.assertEqual(result.provider_info.raw["server_elapsed_ms"], 12)
        self.assertEqual(server.paths, ["/v1/audio/transcriptions"])
        self.assertIn("multipart/form-data", server.content_types[0])

    async def test_qwen3_streaming_api_uses_streaming_endpoints(self) -> None:
        with _Qwen3StreamingApiMockServer() as server:
            client = Qwen3StreamingApiAsrClient(
                Qwen3StreamingApiAsrConfig(base_url=server.base_url, language="zh-CN", timeout_s=5)
            )

            start = await client.start()
            chunk = await client.send_chunk(session_id="stream_1", pcm=b"\x01\x00", audio_format="pcm_s16le")
            finish = await client.finish(session_id="stream_1")
            await client.cancel(session_id="stream_1")

        self.assertEqual(start["session_id"], "stream_1")
        self.assertEqual(chunk["text"], "你")
        self.assertEqual(finish["text"], "你好")
        self.assertEqual(server.chunk_bodies, [b"\x01\x00"])
        self.assertEqual(
            [parse.urlsplit(path).path for path in server.paths],
            [
                "/v1/audio/streaming/start",
                "/v1/audio/streaming/chunk",
                "/v1/audio/streaming/finish",
                "/v1/audio/streaming/session/stream_1",
            ],
        )


class FunAsrApiAsrClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_funasr_api_posts_model_and_parses_text(self) -> None:
        with _FunAsrApiMockServer() as server:
            client = create_asr_client(
                AsrClientConfig(
                    provider="funasr_api",
                    url=server.base_url,
                    model="fun-asr-nano",
                    language="zh",
                    max_queue_size=1,
                    timeout_s=5,
                )
            )
            try:
                pcm = _pcm_bytes(ms=120)
                result = await client.transcribe(
                    AsrRequest(
                        metadata=_metadata(bytes_len=len(pcm)),
                        audio_bytes=pcm,
                        trace_id="funasr-api-test",
                    )
                )
            finally:
                await client.close()

        self.assertIsInstance(client, FunAsrApiAsrClient)
        self.assertEqual(result.transcript, "你好")
        self.assertEqual(result.provider_info.provider, "funasr_api")
        self.assertEqual(result.provider_info.model, "fun-asr-nano")
        self.assertEqual(result.provider_info.raw["server_elapsed_ms"], 9)
        self.assertEqual(server.paths, ["/v1/audio/transcriptions"])
        body = server.bodies[0]
        self.assertIn(b'name="file"', body)
        self.assertIn(b'name="model"', body)
        self.assertIn(b"fun-asr-nano", body)
        self.assertIn(b'name="language"', body)
        self.assertIn(b"zh", body)

    async def test_funasr_api_provider_error_and_queue_busy(self) -> None:
        with _FunAsrApiMockServer(error_payload=True) as server:
            client = create_asr_client(
                AsrClientConfig(provider="funasr_api", url=server.base_url, timeout_s=5)
            )
            try:
                try:
                    await client.transcribe(_request("funasr-error"))
                except AsrProviderError as exc:
                    error_exc = exc
                else:
                    self.fail("funasr_api provider error was not raised")
            finally:
                await client.close()
        self.assertEqual(error_exc.code, ASR_PROVIDER_ERROR)

        with _FunAsrApiMockServer(delay_s=0.4) as slow_server:
            busy_client = create_asr_client(
                AsrClientConfig(
                    provider="funasr_api",
                    url=slow_server.base_url,
                    max_queue_size=1,
                    timeout_s=5,
                )
            )
            first = asyncio.create_task(busy_client.transcribe(_request("funasr-busy-1")))
            second: asyncio.Task[object] | None = None
            try:
                await asyncio.to_thread(slow_server.started.wait, 2)
                second = asyncio.create_task(busy_client.transcribe(_request("funasr-busy-2")))
                await asyncio.sleep(0.01)
                try:
                    await busy_client.transcribe(_request("funasr-busy-3"))
                except AsrProviderError as exc:
                    busy_exc = exc
                else:
                    self.fail("funasr_api queue busy was not raised")
            finally:
                tasks = [first, *([second] if second is not None else [])]
                await asyncio.gather(*tasks, return_exceptions=True)
                await busy_client.close()
        self.assertEqual(busy_exc.code, ASR_PROVIDER_BUSY)


async def _unlink_path(path: Path) -> None:
    path.unlink(missing_ok=True)


def _client_with_model(model: Any) -> Qwen3LocalAsrClient:
    with _patched_load_model(model):
        return Qwen3LocalAsrClient(Qwen3LocalAsrConfig(model_path="local-test-model", max_queue_size=2))


class _patched_load_model:
    def __init__(self, model: Any) -> None:
        self.model = model
        self.state = {"call_count": 0}
        self.original = Qwen3LocalAsrClient._load_model

    def __enter__(self) -> dict[str, int]:
        model = self.model
        state = self.state

        def replacement(instance: Qwen3LocalAsrClient) -> Any:
            state["call_count"] += 1
            return model

        Qwen3LocalAsrClient._load_model = replacement
        return state

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        Qwen3LocalAsrClient._load_model = self.original


class _Qwen3ApiMockServer:
    def __init__(self) -> None:
        self.paths: list[str] = []
        self.content_types: list[str] = []
        self._server: ThreadingHTTPServer | None = None

    @property
    def base_url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def __enter__(self) -> "_Qwen3ApiMockServer":
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                owner.paths.append(self.path)
                owner.content_types.append(self.headers.get("Content-Type", ""))
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                if self.path != "/v1/audio/transcriptions" or b'name="file"' not in body:
                    self.send_error(400)
                    return
                data = json.dumps(
                    {
                        "text": "api test text",
                        "language": "Chinese",
                        "elapsed_ms": 12,
                        "bytes_len": len(body),
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        assert self._server is not None
        self._server.shutdown()
        self._server.server_close()


class _Qwen3StreamingApiMockServer:
    def __init__(self) -> None:
        self.paths: list[str] = []
        self.chunk_bodies: list[bytes] = []
        self._server: ThreadingHTTPServer | None = None

    @property
    def base_url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def __enter__(self) -> "_Qwen3StreamingApiMockServer":
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                owner.paths.append(self.path)
                path = parse.urlsplit(self.path).path
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                if path == "/v1/audio/streaming/start":
                    self._json({"session_id": "stream_1"})
                    return
                if path == "/v1/audio/streaming/chunk":
                    owner.chunk_bodies.append(body)
                    self._json({"session_id": "stream_1", "text": "你", "final": False})
                    return
                if path == "/v1/audio/streaming/finish":
                    self._json({"session_id": "stream_1", "text": "你好", "final": True})
                    return
                self.send_error(404)

            def do_DELETE(self) -> None:
                owner.paths.append(self.path)
                self._json({"session_id": "stream_1", "cancelled": True})

            def _json(self, payload: dict[str, object]) -> None:
                data = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        assert self._server is not None
        self._server.shutdown()
        self._server.server_close()


class _FunAsrApiMockServer:
    def __init__(self, *, delay_s: float = 0.0, error_payload: bool = False) -> None:
        self.delay_s = delay_s
        self.error_payload = error_payload
        self.paths: list[str] = []
        self.bodies: list[bytes] = []
        self.started = threading.Event()
        self._server: ThreadingHTTPServer | None = None

    @property
    def base_url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def __enter__(self) -> "_FunAsrApiMockServer":
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                owner.started.set()
                owner.paths.append(self.path)
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                owner.bodies.append(body)
                if owner.delay_s:
                    time.sleep(owner.delay_s)
                if self.path != "/v1/audio/transcriptions" or b'name="file"' not in body:
                    self.send_error(400)
                    return
                if owner.error_payload:
                    self.send_response(200)
                    data = b'{"error":"funasr failed"}'
                else:
                    self.send_response(200)
                    data = json.dumps(
                        {
                            "text": "你好",
                            "elapsed_ms": 9,
                            "language": "zh",
                            "segments": [{"text": "你", "start": 0, "end": 100}],
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        assert self._server is not None
        self._server.shutdown()
        self._server.server_close()


def _case_payload(
    *,
    case_id: str,
    provider: str,
    mode: str,
    started_at_ms: int,
    ended_at_ms: int,
    assertions: list[str],
    errors: list[dict[str, str]],
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "suite": "clients/asr_client",
        "result": "passed",
        "started_at_ms": started_at_ms,
        "ended_at_ms": ended_at_ms,
        "duration_ms": ended_at_ms - started_at_ms,
        "provider": provider,
        "mode": mode,
        "assertions": [{"name": assertion, "result": "passed"} for assertion in assertions],
        "errors": errors,
        **(extra or {}),
    }
