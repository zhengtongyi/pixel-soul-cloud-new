from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass

from cloud_new.clients.llm_client import LlmClient, LlmClientError, LlmMessage, LlmRequest
from cloud_new.clients.llm_client.errors import LLM_PROVIDER_TIMEOUT


_LOG = logging.getLogger(__name__)
CONTROL_PROBE_TIMEOUT_S = 2.0
_CONTROL_CANONICAL_TEXT = {
    "stop_output": "停止播放",
    "end_session": "结束会话",
    "volume_up": "音量增大",
    "volume_down": "音量减小",
}
_CONTROL_PROBE_SYSTEM_PROMPT = (
    "你是控制意图分类器，只输出 JSON 对象，不要输出 Markdown 或解释。"
    'JSON schema: {"route":"control|normal|uncertain","control_id":"stop_output|end_session|volume_up|volume_down|null","text":"停止播放|结束会话|音量增大|音量减小|null"}。'
    "只有用户明确要求停止播放、结束会话、增大音量或减小音量时才 route=control；否定、引用、解释含义或不确定时 route=normal 或 uncertain。"
)


@dataclass(frozen=True)
class ControlProbeResult:
    route: str
    control_id: str | None
    text: str | None
    reason: str | None = None


class ControlIntentClassifier:
    def __init__(
        self,
        *,
        llm_client: LlmClient,
        timeout_s: float = CONTROL_PROBE_TIMEOUT_S,
        model: str | None = None,
    ) -> None:
        self._llm_client = llm_client
        self._timeout_s = timeout_s
        self._model = model

    async def classify(
        self,
        *,
        user_text: str,
        device_id: str,
        session_id: str,
        turn_id: str,
        trace_id: str | None,
    ) -> ControlProbeResult:
        started = time.monotonic()
        request = LlmRequest(
            messages=[
                LlmMessage(role="system", content=_CONTROL_PROBE_SYSTEM_PROMPT),
                LlmMessage(role="user", content=user_text),
            ],
            model=self._model,
            temperature=0.0,
            max_tokens=120,
            timeout_s=self._timeout_s,
            trace_id=trace_id,
        )
        try:
            result = await self._llm_client.complete(request)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            _LOG.info("control probe fallback: timeout elapsed_ms=%s", _elapsed_ms(started))
            return _normal("provider_timeout")
        except LlmClientError as exc:
            if exc.code == LLM_PROVIDER_TIMEOUT:
                _LOG.info("control probe fallback: provider_timeout elapsed_ms=%s", _elapsed_ms(started))
                return _normal("provider_timeout")
            _LOG.info("control probe fallback: provider_error code=%s elapsed_ms=%s", exc.code, _elapsed_ms(started))
            return _normal("provider_error")
        except Exception:
            _LOG.info("control probe fallback: provider_error elapsed_ms=%s", _elapsed_ms(started))
            return _normal("provider_error")

        parsed = parse_control_probe_reply(result.text)
        _LOG.info(
            "control probe result: route=%s control_id=%s reason=%s elapsed_ms=%s",
            parsed.route,
            parsed.control_id,
            parsed.reason,
            _elapsed_ms(started),
        )
        return parsed


def parse_control_probe_reply(reply_text: str) -> ControlProbeResult:
    try:
        payload = json.loads(reply_text.strip())
    except json.JSONDecodeError:
        return _normal("invalid_json")
    if not isinstance(payload, dict):
        return _normal("invalid_json")

    route = payload.get("route")
    if route not in {"control", "normal", "uncertain"}:
        return _normal("invalid_route")
    if "control_id" not in payload or "text" not in payload:
        return _normal("missing_field")

    control_id = payload.get("control_id")
    text = payload.get("text")
    if route != "control":
        return _normal(route)
    if not isinstance(control_id, str) or not isinstance(text, str):
        return _normal("missing_control")
    if _CONTROL_CANONICAL_TEXT.get(control_id) != text:
        return _normal("control_mismatch")
    return ControlProbeResult(route="control", control_id=control_id, text=text)


def _normal(reason: str) -> ControlProbeResult:
    return ControlProbeResult(route="normal", control_id=None, text=None, reason=reason)


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
