"""Hermes Voice Bridge package."""

from hermes_voice_bridge.config import BridgeConfig
from hermes_voice_bridge.errors import (
    BridgeError,
    HermesRpcError,
    ProtocolViolationError,
    SubscriptionAuthError,
    VoiceConnectionError,
)

__all__ = [
    "BridgeConfig",
    "BridgeError",
    "HermesRpcError",
    "ProtocolViolationError",
    "SubscriptionAuthError",
    "VoiceConnectionError",
]
