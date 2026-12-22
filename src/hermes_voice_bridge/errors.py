"""Custom exceptions for Hermes Voice Bridge."""

from __future__ import annotations

from typing import Any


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
