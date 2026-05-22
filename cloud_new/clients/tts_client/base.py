from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol

from .types import TtsAudioRef, TtsRequest, TtsResult


class TtsClient(Protocol):
    async def synthesize(self, request: TtsRequest) -> TtsResult:
        """Synthesize one completed text request into provider raw audio."""
        ...

    def stream_synthesize(self, request: TtsRequest) -> AsyncIterator[TtsAudioRef]:
        """Stream provider raw audio chunks for one completed text request."""
        ...

    async def close(self, *, drain: bool = True, timeout_s: float = 10.0) -> None:
        """Release provider resources and stop accepting new work."""
        ...
