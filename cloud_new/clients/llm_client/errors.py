from __future__ import annotations


LLM_INVALID_CONFIG = "invalid_config"
LLM_INVALID_REQUEST = "invalid_request"
LLM_PROVIDER_BAD_RESPONSE = "provider_bad_response"
LLM_PROVIDER_HTTP_ERROR = "provider_http_error"
LLM_PROVIDER_TIMEOUT = "provider_timeout"
LLM_UNSUPPORTED_PROVIDER = "unsupported_provider"


class LlmClientError(Exception):
    def __init__(self, code: str, message: str, *, provider: str | None = None, raw: object | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.provider = provider
        self.raw = raw
