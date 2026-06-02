from __future__ import annotations

import asyncio
import json
import logging
import time
import unicodedata
from dataclasses import dataclass
from typing import Protocol

from cloud_new.clients.llm_client import LlmClient, LlmClientError, LlmMessage, LlmRequest
from cloud_new.clients.llm_client.errors import LLM_PROVIDER_TIMEOUT


_LOG = logging.getLogger(__name__)
CONTROL_PROBE_TIMEOUT_S = 2.0
CONTROL_ACTION_CONFIDENCE_THRESHOLD = 0.85
CONTROL_INTENTS = {"normal", "stop_output", "end_session", "control"}
CONTROL_ACTIONS = {"volume_up", "volume_down", "pause", "next", "previous"}
CONTROL_LABELS = {
    "normal",
    "stop_output",
    "end_session",
    "control:volume_up",
    "control:volume_down",
    "control:pause",
    "control:next",
    "control:previous",
}
_CONTROL_CANONICAL_TEXT = {
    "stop_output": "停止播放",
    "end_session": "结束会话",
    "volume_up": "音量增大",
    "volume_down": "音量减小",
    "pause": "暂停",
    "next": "下一首",
    "previous": "上一首",
}
_CONTROL_PROBE_SYSTEM_PROMPT = (
    "你是控制意图分类器，只输出 JSON 对象，不要输出 Markdown 或解释。"
    'JSON schema: {"intent":"normal|stop_output|end_session|control",'
    '"control_action":"volume_up|volume_down|pause|next|previous|null",'
    '"confidence":0.0,"reason":"short_reason"}。'
    "只有用户明确要求停止当前播放时 intent=stop_output；明确要求结束会话时 intent=end_session；"
    "明确要求控制设备音量、暂停、上一首或下一首时 intent=control，并填写 control_action；"
    "普通对话、否定控制、引用控制词、解释词义或不确定时 intent=normal。"
)
_ASR_HARD_NEGATIVE_TEXTS = {
    "照",
    "白白",
    "白白了",
    "白了",
    "再贱",
    "再见词",
}
_SHORT_CONTROL_TEXT_ALLOWLIST = {
    "暂停",
    "小声",
    "大声",
    "轻点",
    "响点",
    "高点",
    "低点",
}


@dataclass(frozen=True)
class ControlProbeResult:
    route: str
    control_id: str | None
    text: str | None
    reason: str | None = None
    confidence: float | None = None
    intent: str | None = None
    control_action: str | None = None


class LocalControlIntentProvider(Protocol):
    def classify(self, user_text: str) -> ControlProbeResult:
        ...


class ControlIntentClassifier:
    def __init__(
        self,
        *,
        llm_client: LlmClient,
        timeout_s: float = CONTROL_PROBE_TIMEOUT_S,
        model: str | None = None,
        local_provider: LocalControlIntentProvider | None = None,
        confidence_threshold: float = 0.75,
        fallback_llm: bool = False,
    ) -> None:
        self._llm_client = llm_client
        self._timeout_s = timeout_s
        self._model = model
        self._local_provider = local_provider
        self._confidence_threshold = confidence_threshold
        self._fallback_llm = fallback_llm
        self._local_error_logged = False

    async def start_background_tasks(self) -> None:
        if self._local_provider is None:
            return
        warmup = getattr(self._local_provider, "warmup", None)
        if not callable(warmup):
            return
        started = time.monotonic()
        try:
            await asyncio.to_thread(warmup)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOG.info("control local classifier warmup failed; classifier will degrade to normal", exc_info=True)
            return
        _LOG.info("control local classifier warmup done elapsed_ms=%s", _elapsed_ms(started))

    async def classify(
        self,
        *,
        user_text: str,
        device_id: str,
        session_id: str,
        turn_id: str,
        trace_id: str | None,
    ) -> ControlProbeResult:
        if self._local_provider is not None:
            local_started = time.monotonic()
            try:
                local_result = await asyncio.to_thread(self._local_provider.classify, user_text)
            except asyncio.CancelledError:
                raise
            except Exception:
                if not self._local_error_logged:
                    _LOG.info("control local classifier degraded: model_error turn_id=%s", turn_id, exc_info=True)
                    self._local_error_logged = True
                else:
                    _LOG.info("control local classifier degraded: model_error turn_id=%s", turn_id)
                if not self._fallback_llm:
                    return _normal("model_error")
            else:
                normalized = normalize_control_result(local_result, reason="local_minilm")
                guarded = _guard_local_result(user_text, normalized)
                _LOG.info(
                    "control local classifier result: intent=%s control_action=%s confidence=%s reason=%s elapsed_ms=%s",
                    normalized.intent,
                    normalized.control_action,
                    normalized.confidence,
                    normalized.reason,
                    _elapsed_ms(local_started),
                )
                if guarded is not None:
                    return guarded
                threshold = _local_confidence_threshold(normalized, self._confidence_threshold)
                if _is_confident(normalized, threshold):
                    return normalized
                if not self._fallback_llm:
                    return _normal("local_low_confidence", confidence=normalized.confidence)

        return await self._classify_with_llm(user_text=user_text, trace_id=trace_id)

    async def _classify_with_llm(self, *, user_text: str, trace_id: str | None) -> ControlProbeResult:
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
            _LOG.info("control probe fallback: provider_error elapsed_ms=%s", _elapsed_ms(started), exc_info=True)
            return _normal("provider_error")

        parsed = parse_control_probe_reply(result.text)
        _LOG.info(
            "control probe result: intent=%s control_action=%s route=%s control_id=%s reason=%s elapsed_ms=%s",
            parsed.intent,
            parsed.control_action,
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

    if "intent" in payload:
        return _parse_intent_payload(payload)
    return _parse_legacy_payload(payload)


def normalize_control_result(result: ControlProbeResult, *, reason: str | None = None) -> ControlProbeResult:
    if result.intent in CONTROL_INTENTS:
        intent = result.intent
        control_action = result.control_action
    elif result.route == "control" and result.control_id in {"stop_output", "end_session"}:
        intent = result.control_id
        control_action = None
    elif result.route == "control" and result.control_id in CONTROL_ACTIONS:
        intent = "control"
        control_action = result.control_id
    elif result.route == "normal":
        intent = "normal"
        control_action = None
    else:
        return _normal(reason or result.reason or "invalid_result", confidence=result.confidence)

    if intent == "normal":
        return _normal(reason or result.reason or "normal", confidence=result.confidence)
    if intent in {"stop_output", "end_session"}:
        if control_action is not None:
            return _normal("invalid_control_action", confidence=result.confidence)
        return _control(intent, intent=intent, reason=reason or result.reason, confidence=result.confidence)
    if intent == "control":
        if control_action not in CONTROL_ACTIONS:
            return _normal("missing_control_action", confidence=result.confidence)
        return _control(
            control_action,
            intent="control",
            control_action=control_action,
            reason=reason or result.reason,
            confidence=result.confidence,
        )
    return _normal("invalid_intent", confidence=result.confidence)


def result_from_label(label: str, *, confidence: float, reason: str = "local_minilm") -> ControlProbeResult:
    label = label.strip()
    if label == "normal":
        return _normal(reason, confidence=confidence)
    if label in {"stop_output", "end_session"}:
        return _control(label, intent=label, reason=reason, confidence=confidence)
    if label.startswith("control:"):
        action = label.split(":", 1)[1]
        if action in CONTROL_ACTIONS:
            return _control(action, intent="control", control_action=action, reason=reason, confidence=confidence)
    return _normal("invalid_label", confidence=confidence)


def _parse_intent_payload(payload: dict[str, object]) -> ControlProbeResult:
    intent = payload.get("intent")
    if intent not in CONTROL_INTENTS:
        return _normal("invalid_intent")
    confidence = _optional_confidence(payload.get("confidence"))
    reason = payload.get("reason") if isinstance(payload.get("reason"), str) else None
    control_action = payload.get("control_action")

    if intent == "normal":
        if control_action is not None:
            return _normal("invalid_control_action", confidence=confidence)
        return _normal(reason or "normal", confidence=confidence)
    if intent in {"stop_output", "end_session"}:
        if control_action is not None:
            return _normal("invalid_control_action", confidence=confidence)
        return _control(intent, intent=intent, reason=reason, confidence=confidence)
    if intent == "control":
        if control_action not in CONTROL_ACTIONS:
            return _normal("missing_control_action", confidence=confidence)
        return _control(
            str(control_action),
            intent="control",
            control_action=str(control_action),
            reason=reason,
            confidence=confidence,
        )
    return _normal("invalid_intent", confidence=confidence)


def _parse_legacy_payload(payload: dict[str, object]) -> ControlProbeResult:
    route = payload.get("route")
    if route not in {"control", "normal", "uncertain"}:
        return _normal("invalid_route")
    if "control_id" not in payload or "text" not in payload:
        return _normal("missing_field")

    control_id = payload.get("control_id")
    text = payload.get("text")
    if route != "control":
        return _normal(str(route))
    if not isinstance(control_id, str) or not isinstance(text, str):
        return _normal("missing_control")
    if _CONTROL_CANONICAL_TEXT.get(control_id) != text:
        return _normal("control_mismatch")
    return normalize_control_result(
        ControlProbeResult(
            route="control",
            control_id=control_id,
            text=text,
            reason="llm_fallback",
        )
    )


def _control(
    control_id: str,
    *,
    intent: str,
    control_action: str | None = None,
    reason: str | None = None,
    confidence: float | None = None,
) -> ControlProbeResult:
    return ControlProbeResult(
        route="control",
        control_id=control_id,
        text=_CONTROL_CANONICAL_TEXT.get(control_id),
        reason=reason,
        confidence=confidence,
        intent=intent,
        control_action=control_action,
    )


def _normal(reason: str, *, confidence: float | None = None) -> ControlProbeResult:
    return ControlProbeResult(
        route="normal",
        control_id=None,
        text=None,
        reason=reason,
        confidence=confidence,
        intent="normal",
        control_action=None,
    )


def _is_confident(result: ControlProbeResult, threshold: float) -> bool:
    return result.confidence is not None and result.confidence >= threshold


def _guard_local_result(user_text: str, result: ControlProbeResult) -> ControlProbeResult | None:
    if result.intent == "normal":
        return None
    key = _control_text_key(user_text)
    if key in _ASR_HARD_NEGATIVE_TEXTS:
        return _normal("asr_hard_negative", confidence=result.confidence)
    if result.intent == "control" and len(key) <= 2 and key not in _SHORT_CONTROL_TEXT_ALLOWLIST:
        return _normal("short_control_text", confidence=result.confidence)
    return None


def _local_confidence_threshold(result: ControlProbeResult, base_threshold: float) -> float:
    if result.intent == "control":
        return max(base_threshold, CONTROL_ACTION_CONFIDENCE_THRESHOLD)
    return base_threshold


def _control_text_key(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return "".join(
        ch
        for ch in normalized
        if not ch.isspace()
        and not unicodedata.category(ch).startswith("P")
        and not unicodedata.category(ch).startswith("S")
    )


def _optional_confidence(value: object) -> float | None:
    if value is None:
        return None
    try:
        confidence = float(value)
    except (TypeError, ValueError):
        return None
    if confidence < 0:
        return 0.0
    if confidence > 1:
        return 1.0
    return confidence


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
