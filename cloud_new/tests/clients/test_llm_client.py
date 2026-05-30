from __future__ import annotations

import json
import socket
import unittest
from pathlib import Path
from urllib import error as url_error

from cloud_new.clients.llm_client import (
    LlmClientError,
    LlmMessage,
    LlmRequest,
    OpenAILlmClient,
    OpenAILlmConfig,
    create_llm_client_from_config_file,
    load_llm_client_config,
)


class OpenAILlmClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_openai_llm_client_builds_chat_completion_payload(self) -> None:
        opener = FakeOpenAIResponder(
            {"choices": [{"message": {"content": '{"route":"normal","control_id":null,"text":null}'}}]}
        )
        client = OpenAILlmClient(
            OpenAILlmConfig(
                base_url="http://127.0.0.1:8645/v1/chat/completions",
                model="deepseek-v4-flash",
                api_key_env=None,
                timeout_s=5.0,
                temperature=0.0,
                max_tokens=120,
            ),
            opener=opener.open,
        )

        await client.complete(
            LlmRequest(
                messages=[
                    LlmMessage(role="system", content="只输出 JSON"),
                    LlmMessage(role="user", content="请你停一下"),
                ],
                trace_id="trace_001",
            )
        )

        self.assertEqual(opener.urls, ["http://127.0.0.1:8645/v1/chat/completions"])
        self.assertEqual(opener.timeouts, [5.0])
        body = opener.json_bodies[0]
        self.assertEqual(body["model"], "deepseek-v4-flash")
        self.assertEqual(
            body["messages"],
            [
                {"role": "system", "content": "只输出 JSON"},
                {"role": "user", "content": "请你停一下"},
            ],
        )
        self.assertIs(body["stream"], False)
        self.assertEqual(body["temperature"], 0.0)
        self.assertEqual(body["max_tokens"], 120)
        self.assertNotIn("X-Hermes-Session-Id", opener.headers[0])

    async def test_openai_llm_client_returns_choice_message_content(self) -> None:
        opener = FakeOpenAIResponder({"choices": [{"message": {"content": "分类结果"}}]})
        client = OpenAILlmClient(OpenAILlmConfig(api_key_env=None), opener=opener.open)

        response = await client.complete(
            LlmRequest(messages=[LlmMessage(role="user", content="hello")], timeout_s=1.5)
        )

        self.assertEqual(response.text, "分类结果")
        self.assertEqual(response.raw["choices"][0]["message"]["content"], "分类结果")
        self.assertEqual(opener.timeouts, [1.5])

    async def test_openai_llm_client_passes_timeout_as_urlopen_keyword(self) -> None:
        opener = FakeUrllibLikeResponder({"choices": [{"message": {"content": "ok"}}]})
        client = OpenAILlmClient(OpenAILlmConfig(api_key_env=None), opener=opener.open)

        response = await client.complete(
            LlmRequest(messages=[LlmMessage(role="user", content="hello")], timeout_s=1.5)
        )

        self.assertEqual(response.text, "ok")
        self.assertIsNone(opener.data_args[0])
        self.assertEqual(opener.timeouts, [1.5])

    async def test_openai_llm_client_uses_async_complete_interface(self) -> None:
        opener = FakeOpenAIResponder({"choices": [{"message": {"content": "ok"}}]})
        client = OpenAILlmClient(OpenAILlmConfig(api_key_env=None), opener=opener.open)

        response = await client.complete(LlmRequest(messages=[LlmMessage(role="user", content="hello")]))

        self.assertEqual(response.text, "ok")

    async def test_openai_llm_client_maps_provider_failures_to_llm_error(self) -> None:
        cases = [
            socket.timeout("timed out"),
            url_error.HTTPError("http://127.0.0.1", 500, "server error", hdrs=None, fp=FakeErrorBody()),
            b"not-json",
        ]

        for failure in cases:
            with self.subTest(failure=type(failure).__name__):
                opener = FakeOpenAIResponder(failure)
                client = OpenAILlmClient(OpenAILlmConfig(api_key_env=None), opener=opener.open)

                with self.assertRaises(LlmClientError):
                    await client.complete(LlmRequest(messages=[LlmMessage(role="user", content="hello")]))

    async def test_default_config_file_creates_openai_llm_client(self) -> None:
        client = create_llm_client_from_config_file()

        self.assertIsInstance(client, OpenAILlmClient)

    def test_deploy_docker_llm_config_loads_openai_chat_provider(self) -> None:
        config = load_llm_client_config(Path("deploy/docker/config/llm_client.config.json"))

        self.assertEqual(config.provider, "openai_chat")
        self.assertEqual(config.url, "http://host.docker.internal:8645/v1/chat/completions")
        self.assertEqual(config.model, "deepseek-v4-flash")
        self.assertEqual(config.api_key_env, "API_SERVER_KEY")
        self.assertEqual(config.timeout_s, 15.0)
        self.assertEqual(config.temperature, 0.0)
        self.assertEqual(config.max_tokens, 120)


class FakeOpenAIResponder:
    def __init__(self, result: dict[str, object] | bytes | Exception) -> None:
        self.result = result
        self.urls: list[str] = []
        self.timeouts: list[float | None] = []
        self.json_bodies: list[dict[str, object]] = []
        self.headers: list[dict[str, str]] = []

    def open(self, request_obj, timeout: float | None = None):  # noqa: ANN001
        self.urls.append(request_obj.full_url)
        self.timeouts.append(timeout)
        self.json_bodies.append(json.loads(request_obj.data.decode("utf-8")))
        self.headers.append(dict(request_obj.headers))
        if isinstance(self.result, Exception):
            raise self.result
        body = self.result if isinstance(self.result, bytes) else json.dumps(self.result).encode("utf-8")
        return FakeResponse(body)


class FakeUrllibLikeResponder:
    def __init__(self, result: dict[str, object]) -> None:
        self.result = result
        self.data_args: list[object | None] = []
        self.timeouts: list[float | None] = []

    def open(self, request_obj, data=None, timeout: float | None = None):  # noqa: ANN001
        self.data_args.append(data)
        self.timeouts.append(timeout)
        body = json.dumps(self.result).encode("utf-8")
        return FakeResponse(body)


class FakeResponse:
    headers: dict[str, str] = {}

    def __init__(self, body: bytes) -> None:
        self._body = body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:  # noqa: ANN001
        return None

    def read(self) -> bytes:
        return self._body


class FakeErrorBody:
    def read(self) -> bytes:
        return b'{"error":"failed"}'


if __name__ == "__main__":
    unittest.main()
