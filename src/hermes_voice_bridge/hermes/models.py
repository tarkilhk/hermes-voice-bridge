"""Typed models for Hermes REST and WebSocket JSON-RPC interfaces."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class VoiceLiveEngineStatus:
    """Per-engine status entry returned by ``GET /api/audio/voice-live/status``."""

    available: bool
    auth: str | None
    source: str | None
    credentials: Any = None
    model: str | None = None
    voice: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class VoiceLiveStatus:
    """Parsed response from ``GET /api/audio/voice-live/status``."""

    engines: dict[str, VoiceLiveEngineStatus]
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VoiceLiveStatus:
        raw_engines = data.get("engines")
        engines: dict[str, VoiceLiveEngineStatus] = {}
        if isinstance(raw_engines, dict):
            for name, entry in raw_engines.items():
                if not isinstance(entry, dict):
                    continue
                engines[str(name)] = VoiceLiveEngineStatus(
                    available=entry.get("available") is True,
                    auth=entry.get("auth") if isinstance(entry.get("auth"), str) else None,
                    source=entry.get("source") if isinstance(entry.get("source"), str) else None,
                    credentials=entry.get("credentials"),
                    model=entry.get("model") if isinstance(entry.get("model"), str) else None,
                    voice=entry.get("voice") if isinstance(entry.get("voice"), str) else None,
                    raw=dict(entry),
                )
        return cls(engines=engines, raw=dict(data))


@dataclass(frozen=True, slots=True)
class VoiceLiveSessionResponse:
    """Parsed response from ``POST /api/audio/voice-live/session``."""

    ok: bool
    session_id: str | None
    sdp_answer: str | None
    protocol: str | None
    engine: str | None
    greeting: str | None
    has_auth_fallback: bool
    auth_fallback: Any
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VoiceLiveSessionResponse:
        session_obj = data.get("session")
        session_id = (
            session_obj.get("id")
            if isinstance(session_obj, dict) and isinstance(session_obj.get("id"), str)
            else None
        )
        transport_obj = data.get("transport")
        sdp_answer = (
            transport_obj.get("sdp")
            if isinstance(transport_obj, dict) and isinstance(transport_obj.get("sdp"), str)
            else None
        )
        return cls(
            ok=data.get("ok") is True,
            session_id=session_id,
            sdp_answer=sdp_answer,
            protocol=data.get("protocol") if isinstance(data.get("protocol"), str) else None,
            engine=data.get("engine") if isinstance(data.get("engine"), str) else None,
            greeting=data.get("greeting") if isinstance(data.get("greeting"), str) else None,
            has_auth_fallback="auth_fallback" in data,
            auth_fallback=data.get("auth_fallback"),
            raw=dict(data),
        )


@dataclass(frozen=True, slots=True)
class HermesEvent:
    """Streaming notification emitted by Hermes over ``/api/ws``."""

    method: str
    params: dict[str, Any]
    session_id: str | None = None


@dataclass(frozen=True, slots=True)
class HermesServerRequest:
    """Interactive server->client request from Hermes over ``/api/ws`` (approval / clarify)."""

    method: str
    params: dict[str, Any]
    rpc_id: str | int | None = None
    request_id: str | None = None
    session_id: str | None = None
