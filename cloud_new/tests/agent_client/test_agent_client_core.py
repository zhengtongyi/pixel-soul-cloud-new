from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import cloud_new.clients.agent_client.client_openai_chat as client_openai_chat

from cloud_new.clients.agent_client import (
    AgentClientConfig,
    AgentInputError,
    AgentProviderError,
    AgentRequest,
    AgentRequestMetadata,
    AgentUnsupportedFeatureError,
    create_agent_client,
    load_agent_client_config,
)


class AgentClientTests(unittest.TestCase):
    def test_config_loads_openai_chat_provider(self) -> None:
        config = load_agent_client_config(_example_config_path())

        self.assertEqual(config.provider, "openai_chat")
        self.assertEqual(config.url, "http://127.0.0.1:8645/v1/chat/completions")
        self.assertEqual(config.model, "deepseek-v4-flash")
        self.assertEqual(config.api_key_env, "API_SERVER_KEY")
        self.assertEqual(config.session_header, "X-Hermes-Session-Id")
        self.assertEqual(config.max_text_chars, 4000)
        self.assertEqual(config.timeout_s, 120.0)
        self.assertIs(config.streaming, True)
        self.assertEqual(config.hermes_profile, "deepseek-v4-flash")
        self.assertEqual(config.hermes_port, 8645)
        self.assertEqual(config.warmup_interval_s, 35.0)
        self.assertEqual(config.warmup_timeout_s, 15.0)
        self.assertEqual(config.warmup_agent_session_key, "pixel_soul_agent_warmup")
        self.assertIn("只回复数字 1", config.warmup_text or "")

    def test_config_env_override_loads_mock_provider(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "agent_client.config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "default_provider": "mock",
                        "providers": {
                            "mock": {
                                "max_text_chars": 12,
                                "timeout_s": 3,
                                "streaming": True,
                            }
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"PIXEL_SOUL_AGENT_CONFIG": str(config_path)}):
                config = load_agent_client_config()

        self.assertEqual(config.provider, "mock")
        self.assertEqual(config.max_text_chars, 12)
        self.assertEqual(config.timeout_s, 3.0)

    def test_config_rejects_missing_default_provider(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "agent_client.config.json"
            config_path.write_text('{"default_provider":"missing","providers":{"mock":{}}}', encoding="utf-8")

            with self.assertRaises(AgentInputError):
                load_agent_client_config(config_path)

    def test_factory_creates_mock_and_openai_chat_clients(self) -> None:
        mock_client = create_agent_client(AgentClientConfig(provider="mock"))
        openai_client = create_agent_client(
            AgentClientConfig(
                provider="hermes",
                url="http://127.0.0.1:8645/v1/chat/completions",
                model="deepseek-v4-flash",
            )
        )

        self.assertEqual(mock_client.provider, "mock")
        self.assertEqual(openai_client.provider, "openai_chat")

    def test_factory_rejects_invalid_boundaries(self) -> None:
        invalid_configs = [
            AgentClientConfig(provider="mock", max_text_chars=0),
            AgentClientConfig(provider="mock", timeout_s=0),
            AgentClientConfig(provider="openai_chat", url="", model="deepseek-v4-flash"),
            AgentClientConfig(provider="openai_chat", url="http://127.0.0.1:1/v1/chat/completions", model=""),
            AgentClientConfig(provider="openai_chat", url="ftp://127.0.0.1/v1/chat/completions", model="deepseek-v4-flash"),
            AgentClientConfig(provider="openai_chat", hermes_port=0),
        ]

        for config in invalid_configs:
            with self.subTest(config=config):
                with self.assertRaises(AgentInputError):
                    create_agent_client(config)

    def test_factory_rejects_unsupported_provider(self) -> None:
        with self.assertRaises(AgentInputError):
            create_agent_client(AgentClientConfig(provider="openclaw"))

    def test_request_validation_rejects_invalid_inputs(self) -> None:
        client = create_agent_client(AgentClientConfig(provider="mock", max_text_chars=4))
        invalid_requests = [
            AgentRequest(user_text="   ", metadata=_metadata()),
            AgentRequest(user_text="超过四个字", metadata=_metadata()),
            AgentRequest(user_text="你好", metadata=AgentRequestMetadata(device_id="", session_id="sess_1")),
            AgentRequest(user_text="你好", metadata=AgentRequestMetadata(device_id="dev_1", session_id="")),
            AgentRequest(user_text="你好", metadata=AgentRequestMetadata(device_id="dev_1", session_id="sess_1", agent_session_key="")),
            AgentRequest(user_text="你好", metadata=_metadata(), timeout_s=0),
            AgentRequest(user_text="你好", metadata=_metadata(), timeout_s=-1),
        ]

        invalid_requests.append(AgentRequest(user_text="warmup", metadata=_metadata(), max_tokens=0))

        for request_obj in invalid_requests:
            with self.subTest(request=request_obj):
                with self.assertRaises(AgentInputError):
                    asyncio.run(client.run(request_obj))

    def test_mock_agent_run_and_stream(self) -> None:
        client = create_agent_client(AgentClientConfig(provider="mock"))
        request_obj = AgentRequest(user_text="你好，小智", metadata=_metadata(), agent_hint="回答短一点")

        result = asyncio.run(client.run(request_obj))
        events = asyncio.run(_collect_stream(client.stream(request_obj)))

        self.assertEqual(result.reply_text, "mock-agent: 你好，小智")
        self.assertEqual(events[-1].event_type, "done")
        self.assertEqual(events[-1].full_text, result.reply_text)
        self.assertGreater(len([event for event in events if event.event_type == "delta"]), 0)

    def test_mock_agent_streaming_can_be_disabled(self) -> None:
        client = create_agent_client(AgentClientConfig(provider="mock", streaming=False))

        with self.assertRaises(AgentUnsupportedFeatureError):
            asyncio.run(_collect_stream(client.stream(AgentRequest(user_text="你好", metadata=_metadata()))))

    def test_openai_chat_sends_expected_payload_and_headers(self) -> None:
        with _OpenAIChatMockServer() as server:
            client = create_agent_client(
                AgentClientConfig(
                    provider="openai_chat",
                    url=server.base_url,
                    model="deepseek-v4-flash",
                    api_key_env="API_SERVER_KEY",
                    session_header="X-Hermes-Session-Id",
                    timeout_s=5,
                )
            )
            request_obj = AgentRequest(
                user_text="你好，小智",
                metadata=_metadata(agent_session_key="agent-session-key-123"),
                agent_hint="只回复一句话",
            )

            with patch.dict(os.environ, {"API_SERVER_KEY": "test-secret"}):
                result = asyncio.run(client.run(request_obj))

        self.assertEqual(result.reply_text, "你好，我在。")
        self.assertEqual(result.provider_info.model, "deepseek-v4-flash")
        self.assertEqual(result.provider_info.raw["diagnostics"]["agent_response_bytes"], server.response_bytes)
        payload = server.payloads[0]
        self.assertEqual(payload["model"], "deepseek-v4-flash")
        self.assertEqual(payload["messages"], [{"role": "user", "content": "你好，小智\n\n[Agent hint]\n只回复一句话"}])
        self.assertIs(payload["stream"], False)
        forbidden_payload_keys = {"user_id", "guest_user_id", "profile_id", "device_id", "session_id"}
        self.assertTrue(forbidden_payload_keys.isdisjoint(payload.keys()))
        self.assertTrue(forbidden_payload_keys.isdisjoint(payload["messages"][0].keys()))
        headers = server.headers_seen[0]
        self.assertEqual(headers["Authorization"], "Bearer test-secret")
        self.assertEqual(headers["X-Hermes-Session-Id"], "agent-session-key-123")

    def test_openai_chat_reads_api_key_from_cloud_new_agent_env_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            env_path = Path(temp_dir) / "agent.env"
            env_path.write_text("API_SERVER_KEY=cloud-new-secret\n", encoding="utf-8")
            with _OpenAIChatMockServer() as server:
                client = create_agent_client(
                    AgentClientConfig(
                        provider="openai_chat",
                        url=server.base_url,
                        model="deepseek-v4-flash",
                        api_key_env="API_SERVER_KEY",
                        timeout_s=5,
                    )
                )
                with (
                    patch.dict(os.environ, {}, clear=True),
                    patch.object(client_openai_chat, "AGENT_CLIENT_ENV_PATH", Path(temp_dir) / "missing.env"),
                    patch.object(client_openai_chat, "AGENT_ENV_PATH", env_path),
                ):
                    asyncio.run(client.run(AgentRequest(user_text="你好", metadata=_metadata())))

        self.assertEqual(server.headers_seen[0]["Authorization"], "Bearer cloud-new-secret")

    def test_openai_chat_reads_api_key_from_agent_client_env(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            client_env_path = Path(temp_dir) / ".env"
            legacy_env_path = Path(temp_dir) / "agent.env"
            client_env_path.write_text("API_SERVER_KEY=agent-client-secret\n", encoding="utf-8")
            legacy_env_path.write_text("API_SERVER_KEY=legacy-secret\n", encoding="utf-8")
            with _OpenAIChatMockServer() as server:
                client = create_agent_client(
                    AgentClientConfig(
                        provider="openai_chat",
                        url=server.base_url,
                        model="deepseek-v4-flash",
                        api_key_env="API_SERVER_KEY",
                        timeout_s=5,
                    )
                )
                with (
                    patch.dict(os.environ, {}, clear=True),
                    patch.object(client_openai_chat, "AGENT_CLIENT_ENV_PATH", client_env_path),
                    patch.object(client_openai_chat, "AGENT_ENV_PATH", legacy_env_path),
                ):
                    asyncio.run(client.run(AgentRequest(user_text="你好", metadata=_metadata())))

        self.assertEqual(server.headers_seen[0]["Authorization"], "Bearer agent-client-secret")

    def test_openai_chat_derives_session_key_without_user_id(self) -> None:
        with _OpenAIChatMockServer() as server:
            client = create_agent_client(
                AgentClientConfig(
                    provider="openai_chat",
                    url=server.base_url,
                    model="deepseek-v4-flash",
                    timeout_s=5,
                )
            )

            asyncio.run(client.run(AgentRequest(user_text="你好", metadata=_metadata(agent_session_key=None))))

        expected = hashlib.sha256("dev_1:sess_1".encode("utf-8")).hexdigest()
        self.assertEqual(server.headers_seen[0]["X-Hermes-Session-Id"], expected)

    def test_openai_chat_rejects_empty_response_text(self) -> None:
        with _OpenAIChatMockServer(json_payload={"choices": [{"message": {"content": ""}}]}) as server:
            client = create_agent_client(
                AgentClientConfig(
                    provider="openai_chat",
                    url=server.base_url,
                    model="deepseek-v4-flash",
                    timeout_s=5,
                )
            )

            with self.assertRaises(AgentProviderError):
                asyncio.run(client.run(AgentRequest(user_text="你好", metadata=_metadata())))

    def test_openai_chat_streaming_events(self) -> None:
        chunks = ["你好", "，", "我在。"]
        with _OpenAIChatMockServer(stream_chunks=chunks) as server:
            client = create_agent_client(
                AgentClientConfig(
                    provider="openai_chat",
                    url=server.base_url,
                    model="deepseek-v4-flash",
                    timeout_s=5,
                    streaming=True,
                )
            )

            events = asyncio.run(_collect_stream(client.stream(AgentRequest(user_text="你好", metadata=_metadata()))))

        self.assertEqual([event.delta for event in events if event.event_type == "delta"], chunks)
        self.assertEqual(events[-1].event_type, "done")
        self.assertEqual(events[-1].full_text, "你好，我在。")
        payload = server.payloads[0]
        self.assertIs(payload["stream"], True)

    def test_openai_chat_runs_idle_warmup_with_fixed_session_key(self) -> None:
        async def run_case() -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
            with _OpenAIChatMockServer(json_payload={"choices": [{"message": {"content": "1"}}]}) as server:
                client = create_agent_client(
                    AgentClientConfig(
                        provider="openai_chat",
                        url=server.base_url,
                        model="deepseek-v4-flash",
                        timeout_s=5,
                        warmup_interval_s=0.05,
                        warmup_timeout_s=1,
                    )
                )
                try:
                    client.start_background_tasks()
                    await _wait_for_payload_count(server, 1)
                    return list(server.payloads), list(server.headers_seen)
                finally:
                    await client.close()

        payloads, headers_seen = asyncio.run(run_case())

        payload = payloads[0]
        self.assertEqual(payload["messages"][0]["content"], "只回复数字 1，不要解释，不要添加标点。")
        self.assertIs(payload["stream"], False)
        self.assertEqual(payload["max_tokens"], 1)
        self.assertEqual(headers_seen[0]["X-Hermes-Session-Id"], "pixel_soul_agent_warmup")

    def test_openai_chat_real_request_suppresses_first_warmup_tick(self) -> None:
        async def run_case() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            with _OpenAIChatMockServer(json_payload={"choices": [{"message": {"content": "1"}}]}) as server:
                client = create_agent_client(
                    AgentClientConfig(
                        provider="openai_chat",
                        url=server.base_url,
                        model="deepseek-v4-flash",
                        timeout_s=5,
                        warmup_interval_s=0.05,
                        warmup_timeout_s=1,
                    )
                )
                try:
                    client.start_background_tasks()
                    await client.run(AgentRequest(user_text="real request", metadata=_metadata()))
                    await asyncio.sleep(0.07)
                    payloads_after_first_tick = list(server.payloads)
                    await _wait_for_payload_count(server, 2)
                    return payloads_after_first_tick, list(server.payloads)
                finally:
                    await client.close()

        payloads_after_first_tick, all_payloads = asyncio.run(run_case())

        self.assertEqual(len(payloads_after_first_tick), 1)
        self.assertEqual(all_payloads[0]["messages"][0]["content"], "real request")
        self.assertEqual(all_payloads[1]["messages"][0]["content"], "只回复数字 1，不要解释，不要添加标点。")

    def test_openai_chat_does_not_warmup_while_real_request_running(self) -> None:
        async def run_case() -> int:
            with _OpenAIChatMockServer(response_delay_s=0.2) as server:
                client = create_agent_client(
                    AgentClientConfig(
                        provider="openai_chat",
                        url=server.base_url,
                        model="deepseek-v4-flash",
                        timeout_s=5,
                        warmup_interval_s=0.02,
                        warmup_timeout_s=1,
                    )
                )
                try:
                    client.start_background_tasks()
                    task = asyncio.create_task(client.run(AgentRequest(user_text="real request", metadata=_metadata())))
                    await _wait_for_payload_count(server, 1)
                    await asyncio.sleep(0.08)
                    payload_count_while_busy = len(server.payloads)
                    await task
                    return payload_count_while_busy
                finally:
                    await client.close()

        self.assertEqual(asyncio.run(run_case()), 1)

    def test_openai_chat_real_request_waits_for_in_flight_warmup(self) -> None:
        async def run_case() -> tuple[int, list[dict[str, Any]]]:
            with _OpenAIChatMockServer(response_delay_s=0.2, json_payload={"choices": [{"message": {"content": "1"}}]}) as server:
                client = create_agent_client(
                    AgentClientConfig(
                        provider="openai_chat",
                        url=server.base_url,
                        model="deepseek-v4-flash",
                        timeout_s=5,
                        warmup_interval_s=0.02,
                        warmup_timeout_s=1,
                    )
                )
                try:
                    client.start_background_tasks()
                    await _wait_for_payload_count(server, 1)
                    task = asyncio.create_task(client.run(AgentRequest(user_text="real request", metadata=_metadata())))
                    await asyncio.sleep(0.05)
                    payload_count_while_warmup_busy = len(server.payloads)
                    await task
                    return payload_count_while_warmup_busy, list(server.payloads)
                finally:
                    await client.close()

        payload_count_while_warmup_busy, payloads = asyncio.run(run_case())

        self.assertEqual(payload_count_while_warmup_busy, 1)
        self.assertEqual(payloads[0]["messages"][0]["content"], "只回复数字 1，不要解释，不要添加标点。")
        self.assertEqual(payloads[1]["messages"][0]["content"], "real request")

    def test_openai_chat_streaming_can_be_disabled(self) -> None:
        client = create_agent_client(
            AgentClientConfig(
                provider="openai_chat",
                url="http://127.0.0.1:1/v1/chat/completions",
                model="deepseek-v4-flash",
                streaming=False,
            )
        )

        with self.assertRaises(AgentUnsupportedFeatureError):
            asyncio.run(_collect_stream(client.stream(AgentRequest(user_text="你好", metadata=_metadata()))))


async def _collect_stream(stream) -> list[Any]:
    events = []
    async for event in stream:
        events.append(event)
    return events


async def _wait_for_payload_count(server: Any, count: int, *, timeout_s: float = 1.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while len(server.payloads) < count:
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(f"expected {count} payloads, got {len(server.payloads)}")
        await asyncio.sleep(0.01)


def _metadata(agent_session_key: str | None = "agent-session-key") -> AgentRequestMetadata:
    return AgentRequestMetadata(
        device_id="dev_1",
        session_id="sess_1",
        turn_id="turn_1",
        agent_session_key=agent_session_key,
        trace_id="trace_1",
    )


def _example_config_path() -> Path:
    return Path(__file__).resolve().parents[2] / "clients" / "agent_client" / "agent_client.config.example.json"


class _OpenAIChatMockServer:
    def __init__(
        self,
        *,
        json_payload: dict[str, Any] | None = None,
        stream_chunks: list[str] | None = None,
        status: int = 200,
        response_delay_s: float = 0,
    ) -> None:
        self.json_payload = json_payload or {"id": "req-1", "choices": [{"message": {"content": "你好，我在。"}}]}
        self.stream_chunks = stream_chunks
        self.status = status
        self.response_delay_s = response_delay_s
        self.payloads: list[dict[str, Any]] = []
        self.headers_seen: list[dict[str, str]] = []
        self.response_bytes = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def __enter__(self) -> "_OpenAIChatMockServer":
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                parent.payloads.append(json.loads(body.decode("utf-8")))
                parent.headers_seen.append({key: value for key, value in self.headers.items()})
                if parent.response_delay_s > 0:
                    import time

                    time.sleep(parent.response_delay_s)
                self.send_response(parent.status)
                if parent.stream_chunks is None:
                    response = json.dumps(parent.json_payload, ensure_ascii=False).encode("utf-8")
                    parent.response_bytes = len(response)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("X-Request-Id", "req-1")
                    self.send_header("Content-Length", str(len(response)))
                    self.end_headers()
                    self.wfile.write(response)
                    return
                payload = b"".join(
                    f"data: {json.dumps({'choices': [{'delta': {'content': chunk}}]}, ensure_ascii=False)}\n\n".encode("utf-8")
                    for chunk in parent.stream_chunks
                ) + b"data: [DONE]\n\n"
                parent.response_bytes = len(payload)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: Any) -> None:
                return None

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host, port = self._server.server_address
        self.base_url = f"http://{host}:{port}/v1/chat/completions"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        assert self._server is not None
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
