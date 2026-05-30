from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class LlmMessage:
    role: str
    content: str


@dataclass(frozen=True)
class LlmRequest:
    messages: list[LlmMessage]
    model: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    timeout_s: float | None = None
    trace_id: str | None = None


@dataclass(frozen=True)
class LlmResponse:
    text: str
    raw: dict[str, object]
