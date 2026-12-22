"""Custom exceptions for Hermes Voice Bridge."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote, quote_plus

_URL_WITH_QUERY_RE = re.compile(
    r"((?:https?|wss?)://[^\s'\"<>?]+)\?[^\s'\"<>]*",
    re.IGNORECASE,
)
_TOKEN_PARAM_RE = re.compile(
    r"([?&](?:token|access_token|api_key)=)[^&\s'\"<>]+",
    re.IGNORECASE,
)


def sanitize_sensitive_text(text: str, secret: str = "") -> str:
    """Strip URL query strings and redact any embedded session token from ``text``."""
    sanitized = _URL_WITH_QUERY_RE.sub(r"\1", text)
    sanitized = _TOKEN_PARAM_RE.sub(r"\1[REDACTED]", sanitized)
    if secret:
        for variant in {secret, quote(secret, safe=""), quote_plus(secret)}:
            if variant:
                sanitized = sanitized.replace(variant, "[REDACTED]")
    return sanitized


class BridgeError(Exception):
    """Base exception for all Hermes Voice Bridge errors."""


class SubscriptionAuthError(BridgeError):
    """Raised when ChatGPT subscription authentication cannot be verified.

    The bridge fails closed and never falls back to paid API keys or Nous credits.
    """


class ProtocolViolationError(BridgeError):
    """Raised when Hermes or the voice peer violates expected wire protocol invariants."""


class VoiceConnectionError(BridgeError):
    """Raised when establishing or maintaining a live voice connection fails."""


class HermesRpcError(BridgeError):
    """Raised when a Hermes REST or WebSocket JSON-RPC call fails."""

    def __init__(
        self,
        message: str,
        *,
        code: int | str | None = None,
        data: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.data = data
