"""Typed models for Hermes REST and WebSocket JSON-RPC interfaces."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ChatGPT subscription GPT-Live (gpt-live-1.1-codex) voice catalog accepted by Hermes.
CHATGPT_LIVE_VOICES: tuple[dict[str, str], ...] = (
    {
        "id": "",
        "label": "Default (Hermes automatic)",
        "description": "Use Hermes profile's default voice",
    },
    {
        "id": "arbor",
        "label": "Arbor",
        "description": "Easygoing, versatile · British-leaning male",
    },
    {
        "id": "vale",
        "label": "Vale",
        "description": "Bright, inquisitive · British-leaning female",
    },
    {
        "id": "cove",
        "label": "Cove",
        "description": "Composed, direct · male",
    },
    {
        "id": "spruce",
        "label": "Spruce",
        "description": "Calm, affirming · male",
    },
    {
        "id": "ember",
        "label": "Ember",
        "description": "Confident, optimistic · male",
    },
    {
        "id": "breeze",
        "label": "Breeze",
        "description": "Animated, earnest · female",
    },
    {
        "id": "juniper",
        "label": "Juniper",
        "description": "Open, upbeat · female",
    },
    {
        "id": "maple",
        "label": "Maple",
        "description": "Cheerful, candid · female",
    },
    {
        "id": "sol",
        "label": "Sol",
        "description": "Savvy, relaxed · female",
    },
)

# OpenAI Live API / Nous-credit GPT-Live (gpt-live-1.1 / gpt-live-1.2) voice catalog.
API_LIVE_VOICES: tuple[dict[str, str], ...] = (
    {
        "id": "",
        "label": "Default (Hermes automatic)",
        "description": "Use Hermes profile's default voice",
    },
    {"id": "cedar", "label": "Cedar", "description": "Warm, grounded · API default"},
    {"id": "marin", "label": "Marin", "description": "Clear, conversational"},
    {"id": "quartz", "label": "Quartz", "description": "Crisp, balanced"},
    {"id": "ripple", "label": "Ripple", "description": "Light, expressive"},
    {"id": "vesper", "label": "Vesper", "description": "Calm, understated"},
    {"id": "willow", "label": "Willow", "description": "Gentle, natural"},
    {"id": "stone", "label": "Stone", "description": "Steady, resonant"},
    {"id": "gleam", "label": "Gleam", "description": "Bright, upbeat"},
    {"id": "meridian", "label": "Meridian", "description": "Measured, articulate"},
    {"id": "bossa", "label": "Bossa", "description": "Relaxed, melodic"},
    {"id": "tempo", "label": "Tempo", "description": "Brisk, energetic"},
    {"id": "beacon", "label": "Beacon", "description": "Clear, direct"},
    {"id": "delta", "label": "Delta", "description": "Smooth, neutral"},
    {"id": "cinder", "label": "Cinder", "description": "Deep, mellow"},
)

CHATGPT_LIVE_VOICE_IDS: frozenset[str] = frozenset(
    entry["id"] for entry in CHATGPT_LIVE_VOICES if entry["id"]
)
API_LIVE_VOICE_IDS: frozenset[str] = frozenset(
    entry["id"] for entry in API_LIVE_VOICES if entry["id"]
)


def voices_for_gpt_live_status(
    source: str | None = None,
    auth_mode: str | None = None,
) -> tuple[dict[str, str], ...]:
    """Return the matching GPT-Live voice catalog for Hermes's active credential mode."""
    src_l = (source or "").strip().lower()
    auth_l = (auth_mode or "").strip().lower()
    if "api" in src_l or "nous" in src_l or auth_l in ("api_key", "nous"):
        return API_LIVE_VOICES
    return CHATGPT_LIVE_VOICES


def normalize_gpt_live_voice(raw: str) -> str:
    """Validate and normalize any Hermes GPT-Live voice name (``""`` for default).

    Accepts ChatGPT subscription voices, OpenAI Live API voices (e.g. ``cedar``, ``marin``),
    and custom voice IDs (e.g. ``voice_...``) without blocking whatever Hermes supports.
    """
    cleaned = raw.strip()
    if cleaned == "":
        return ""
    if len(cleaned) > 128 or any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
        raise ValueError(
            f"Invalid GPT-Live voice {raw!r}: must be a single token with no whitespace or control characters."
        )
    # Preserve case for opaque custom voice IDs (`voice_...`), lowercase built-in names.
    return cleaned if cleaned.startswith("voice_") else cleaned.lower()


# Backwards-compatible alias.
normalize_chatgpt_live_voice = normalize_gpt_live_voice


@dataclass(frozen=True, slots=True)
class VoiceLiveEngineStatus:
    """Per-engine status entry returned by ``GET /api/audio/voice-live/status``."""

    available: bool
    auth: str | None
    source: str | None
    credentials: Any = None
    model: str | None = None
    voice: str | None = None
    reason: str | None = None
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
                    reason=entry.get("reason") if isinstance(entry.get("reason"), str) else None,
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
    release_id: str | None = None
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
        raw_release_id = data.get("release_id")
        release_id = raw_release_id if isinstance(raw_release_id, str) and raw_release_id else None
        return cls(
            ok=data.get("ok") is True,
            session_id=session_id,
            sdp_answer=sdp_answer,
            protocol=data.get("protocol") if isinstance(data.get("protocol"), str) else None,
            engine=data.get("engine") if isinstance(data.get("engine"), str) else None,
            greeting=data.get("greeting") if isinstance(data.get("greeting"), str) else None,
            has_auth_fallback="auth_fallback" in data,
            auth_fallback=data.get("auth_fallback"),
            release_id=release_id,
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
