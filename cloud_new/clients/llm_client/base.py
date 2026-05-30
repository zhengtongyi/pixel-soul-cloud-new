from __future__ import annotations

from typing import Protocol

from .types import LlmRequest, LlmResponse


class LlmClient(Protocol):
    async def complete(self, request: LlmRequest) -> LlmResponse:
        ...

    async def close(self) -> None:
        ...
