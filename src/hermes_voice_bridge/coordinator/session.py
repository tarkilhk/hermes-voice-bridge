"""Pre-connect PCM16 audio buffer, collaborator seams, and VoiceCoordinator."""

from __future__ import annotations

import asyncio
import io
import logging
import re
import time
import wave
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol, runtime_checkable

import numpy as np

from hermes_voice_bridge.config import BridgeConfig
from hermes_voice_bridge.coordinator.handoff import classify_room_routing_intent
from hermes_voice_bridge.coordinator.utterance import (
    DEFAULT_DELEGATION_HOLD_MAX_S,
    DEFAULT_DELEGATION_SETTLE_S,
    SettledAside,
    SettledDelegation,
    UtteranceAccumulator,
)
from hermes_voice_bridge.errors import (
    HermesRpcError,
    ProtocolViolationError,
    SubscriptionAuthError,
    VoiceConnectionError,
    sanitize_sensitive_text,
)
from hermes_voice_bridge.hermes.client import HermesClient
from hermes_voice_bridge.hermes.models import (
    HermesEvent,
    HermesServerRequest,
    normalize_gpt_live_voice,
)
from hermes_voice_bridge.voice.audio import (
    AUDIO_CHANNELS,
    AUDIO_SAMPLE_RATE,
    AUDIO_SAMPLE_WIDTH,
    PcmStreamResampler,
)
from hermes_voice_bridge.voice.speaker_id import (
    HouseholdSpeakerMatcher,
    SpeakerMatchResult,
)
from hermes_voice_bridge.voice.engine import (
    DEFAULT_DEVELOPER_PERSONA,
    LiveVoiceConnection,
    VoiceEngine,
    VoiceSessionContext,
)
from hermes_voice_bridge.voice.frameless_bidi import (
    DelegationCreatedEvent,
    InputTranscriptEvent,
    OutputTranscriptEvent,
    SessionClosedEvent,
    SessionStartedEvent,
    WireErrorEvent,
)

logger = logging.getLogger(__name__)

DEFAULT_PRECONNECT_MAX_DURATION_S = 10.0
BYTES_PER_SECOND_PCM16 = AUDIO_SAMPLE_RATE * AUDIO_CHANNELS * AUDIO_SAMPLE_WIDTH  # 48_000
VOICE_PREVIEW_TEXT = "Hello, nice to meet you. I'm your home voice assistant."
VOICE_PREVIEW_PERSONA = (
    "You are giving a brief voice preview. Speak the provided greeting warmly and naturally, "
    "then stop immediately. Do not add follow-up questions and do not delegate."
)
_VOICE_PREVIEW_CACHE_MAX = 16
_VOICE_PREVIEW_SILENCE_PEAK = 48


def _encode_pcm16_wav(pcm_bytes: bytes) -> bytes:
    """Wrap 24 kHz mono s16le PCM16 bytes in a standard RIFF WAV container in memory."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(AUDIO_CHANNELS)
        wf.setsampwidth(AUDIO_SAMPLE_WIDTH)
        wf.setframerate(AUDIO_SAMPLE_RATE)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()

RoomCallState = Literal["idle", "connecting", "listening", "thinking", "speaking"]
AlertCode = Literal["subscription_unavailable", "quota_exceeded", "voice_error"]

_SENTENCE_BOUNDARY_RE = re.compile(r"(?:[.!?]+|\n+)(?:\s+|$)")


def _extract_complete_sentences(text: str) -> tuple[list[str], str]:
    """Split ``text`` into complete sentences ready for speech and any trailing fragment."""
    sentences: list[str] = []
    last_end = 0
    for match in _SENTENCE_BOUNDARY_RE.finditer(text):
        end = match.end()
        # Only split on trailing end-of-string if terminated by punctuation/newline + whitespace
        # or if there is a newline; keep bare sentence-final punctuation at end-of-buffer
        # until whitespace or message.complete confirms it isn't part of e.g. "3.14".
        matched_str = match.group(0)
        if end == len(text) and "\n" not in matched_str and not matched_str[-1].isspace():
            break
        segment = text[last_end:end].strip()
        if segment:
            sentences.append(segment)
        last_end = end
    return sentences, text[last_end:]


class PreConnectAudioBuffer:
    """Bounded in-memory FIFO ring buffer for 24 kHz mono s16le PCM16 audio during connect.

    Captures early speech arriving immediately on ``wake`` while the Live voice connection
    negotiates, flushes in exact FIFO order before live audio begins, and discards all
    buffered bytes immediately on delivery, failure, or close. Zero disk persistence.
    """

    def __init__(
        self,
        *,
        max_duration_s: float = DEFAULT_PRECONNECT_MAX_DURATION_S,
        max_bytes: int | None = None,
    ) -> None:
        if max_bytes is not None:
            if max_bytes < AUDIO_SAMPLE_WIDTH:
                raise ValueError(f"max_bytes must be >= {AUDIO_SAMPLE_WIDTH}, got {max_bytes}")
            capacity = max_bytes - (max_bytes % AUDIO_SAMPLE_WIDTH)
        else:
            if max_duration_s <= 0:
                raise ValueError(f"max_duration_s must be positive, got {max_duration_s}")
            raw_cap = int(round(max_duration_s * BYTES_PER_SECOND_PCM16))
            capacity = max(AUDIO_SAMPLE_WIDTH, raw_cap - (raw_cap % AUDIO_SAMPLE_WIDTH))

        self._max_bytes = capacity
        self._chunks: deque[bytes] = deque()
        self._buffered_bytes = 0
        self._dropped_bytes = 0

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def buffered_bytes(self) -> int:
        return self._buffered_bytes

    @property
    def dropped_bytes(self) -> int:
        return self._dropped_bytes

    @property
    def is_empty(self) -> bool:
        return self._buffered_bytes == 0

    def push(self, pcm_bytes: bytes) -> int:
        """Append PCM16 bytes into the FIFO buffer, evicting oldest bytes if full."""
        if not pcm_bytes:
            return 0

        if len(pcm_bytes) >= self._max_bytes:
            self._dropped_bytes += self._buffered_bytes + (len(pcm_bytes) - self._max_bytes)
            self._chunks.clear()
            trimmed = pcm_bytes[-self._max_bytes :]
            self._chunks.append(trimmed)
            self._buffered_bytes = len(trimmed)
            return len(trimmed)

        self._chunks.append(pcm_bytes)
        self._buffered_bytes += len(pcm_bytes)

        while self._buffered_bytes > self._max_bytes and self._chunks:
            overflow = self._buffered_bytes - self._max_bytes
            head = self._chunks[0]
            if len(head) <= overflow:
                self._chunks.popleft()
                self._buffered_bytes -= len(head)
                self._dropped_bytes += len(head)
            else:
                # Keep sample alignment when trimming the oldest chunk.
                drop = overflow
                if drop % AUDIO_SAMPLE_WIDTH != 0:
                    drop = min(len(head), drop + (AUDIO_SAMPLE_WIDTH - (drop % AUDIO_SAMPLE_WIDTH)))
                self._chunks[0] = head[drop:]
                self._buffered_bytes -= drop
                self._dropped_bytes += drop

        return len(pcm_bytes)

    def drain(self) -> list[bytes]:
        """Return all buffered PCM16 chunks in exact FIFO order and immediately clear memory."""
        if not self._chunks:
            return []
        out = list(self._chunks)
        self._chunks.clear()
        self._buffered_bytes = 0
        return out

    def clear(self) -> None:
        """Immediately discard all buffered audio in memory."""
        self._chunks.clear()
        self._buffered_bytes = 0


@runtime_checkable
class RoomTransportSink(Protocol):
    """Abstract outbound transport for a connected room audio client."""

    @property
    def is_closed(self) -> bool: ...

    async def send_json(self, payload: dict[str, Any]) -> None: ...

    async def send_audio(self, pcm_bytes: bytes) -> None: ...


@dataclass(frozen=True, slots=True)
class RoomSessionHandle:
    """Resolved Hermes Room conversation identity and context for a room."""

    room_id: str
    device_id: str | None
    hermes_session_id: str
    stored_session_id: str | None = None
    resumed: bool = False
    voice_history: list[dict[str, Any]] = field(default_factory=list)
    extra_voice_context: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class RoomSessionProvider(Protocol):
    """Extension seam for Ticket 4/5 room conversation persistence, expiry, resumption & handoff."""

    async def resolve_session(
        self,
        hermes: HermesClient,
        room_id: str,
        *,
        device_id: str | None = None,
    ) -> RoomSessionHandle: ...

    async def on_activity(
        self,
        room_id: str,
        hermes_session_id: str,
        *,
        device_id: str | None = None,
    ) -> None: ...

    async def on_live_connection_ended(
        self,
        room_id: str,
        hermes_session_id: str,
        *,
        reason: str,
        delegation_active: bool = False,
    ) -> None: ...

    def build_room_context(
        self,
        handle: RoomSessionHandle,
        *,
        room_id: str,
        device_id: str | None = None,
    ) -> str: ...


class DefaultRoomSessionProvider:
    """In-memory single/multi-room session provider (baseline for Ticket 2).

    Creates one Hermes session per room on first wake and resumes it on subsequent wakes.
    Ticket 4 replaces or wraps this with durable persistence and inactivity expiry.
    """

    def __init__(self) -> None:
        self._room_sessions: dict[str, str] = {}

    async def resolve_session(
        self,
        hermes: HermesClient,
        room_id: str,
        *,
        device_id: str | None = None,
    ) -> RoomSessionHandle:
        existing_id = self._room_sessions.get(room_id)
        if existing_id:
            try:
                resumed = await hermes.session_resume(existing_id)
                sid = str(resumed.get("session_id") or existing_id)
                stored = str(resumed.get("stored_session_id") or existing_id)
                self._room_sessions[room_id] = stored
                return RoomSessionHandle(
                    room_id=room_id,
                    device_id=device_id,
                    hermes_session_id=sid,
                    stored_session_id=stored,
                    resumed=True,
                )
            except HermesRpcError:
                logger.info(
                    "Stored session %s for room %s could not be resumed; creating fresh session",
                    existing_id,
                    room_id,
                )

        created = await hermes.session_create(
            metadata={"room_id": room_id, "device_id": device_id}
        )
        sid = str(created.get("session_id") or created.get("stored_session_id") or "")
        if not sid:
            raise HermesRpcError(f"Hermes session.create returned no session_id: {created!r}")
        stored = str(created.get("stored_session_id") or sid)
        self._room_sessions[room_id] = stored
        return RoomSessionHandle(
            room_id=room_id,
            device_id=device_id,
            hermes_session_id=sid,
            stored_session_id=stored,
            resumed=False,
        )

    async def on_activity(
        self,
        room_id: str,
        hermes_session_id: str,
        *,
        device_id: str | None = None,
    ) -> None:
        self._room_sessions[room_id] = hermes_session_id

    async def on_live_connection_ended(
        self,
        room_id: str,
        hermes_session_id: str,
        *,
        reason: str,
        delegation_active: bool = False,
    ) -> None:
        # Leave session_id mapped so the next wake in this room resumes the Room conversation.
        return None

    def build_room_context(
        self,
        handle: RoomSessionHandle,
        *,
        room_id: str,
        device_id: str | None = None,
    ) -> str:
        parts = [f"Room: {room_id}"]
        effective_device = device_id or handle.device_id
        if effective_device:
            parts.append(f"Device: {effective_device}")
        header = " | ".join(parts)
        if handle.extra_voice_context:
            return f"{header}\n{handle.extra_voice_context}"
        return header


@runtime_checkable
class CoordinatorControl(Protocol):
    """Safe facade exposed to ResiliencePolicy / Ticket 3 & 5 collaborators."""

    @property
    def call_id(self) -> int: ...

    @property
    def room_id(self) -> str: ...

    @property
    def device_id(self) -> str | None: ...

    @property
    def hermes_session_id(self) -> str | None: ...

    @property
    def active_delegation_id(self) -> str | None: ...

    @property
    def has_pending_delegation(self) -> bool: ...

    @property
    def execution_generation(self) -> int | None: ...

    @property
    def speech_generation(self) -> int: ...

    @property
    def state(self) -> RoomCallState: ...

    @property
    def hermes(self) -> HermesClient: ...

    def send_speakable(
        self,
        text: str,
        *,
        delegation_id: str | None = None,
        generation: int | None = None,
    ) -> bool: ...

    def send_commentary(
        self,
        text: str,
        *,
        delegation_id: str | None = None,
        generation: int | None = None,
    ) -> bool: ...

    async def emit_alert(self, code: AlertCode, message: str) -> None: ...

    async def emit_state(self, state: RoomCallState) -> None: ...

    async def flush_playback(self) -> None: ...

    async def hangup(self, reason: str = "policy_hangup") -> None: ...

    async def switch_hermes_session(self, handle: RoomSessionHandle) -> None: ...


@runtime_checkable
class ResiliencePolicy(Protocol):
    """Extension seam for Ticket 3 floor control, progress cadence, silence timer & approvals."""

    async def on_connection_opened(self, ctrl: CoordinatorControl) -> None: ...

    async def on_connection_closed(self, ctrl: CoordinatorControl, reason: str) -> None: ...

    async def on_user_speech(
        self, ctrl: CoordinatorControl, event: InputTranscriptEvent
    ) -> None: ...

    async def on_assistant_speech(
        self, ctrl: CoordinatorControl, event: OutputTranscriptEvent
    ) -> None: ...

    async def on_playback_done(self, ctrl: CoordinatorControl) -> None: ...

    async def on_barge_in(self, ctrl: CoordinatorControl, *, source: str) -> None: ...

    async def on_utterance_settled(
        self,
        ctrl: CoordinatorControl,
        text: str,
        *,
        is_aside: bool,
        delegation_id: str | None,
    ) -> bool:
        """Return True if the policy consumed the utterance (suppressing default dispatch)."""

    async def on_delegation_started(
        self, ctrl: CoordinatorControl, delegation: SettledDelegation
    ) -> None: ...

    async def on_delegation_completed(
        self, ctrl: CoordinatorControl, delegation_id: str, reply_text: str
    ) -> None: ...

    async def on_hermes_event(self, ctrl: CoordinatorControl, event: HermesEvent) -> None: ...

    async def on_server_request(
        self, ctrl: CoordinatorControl, request: HermesServerRequest
    ) -> None: ...


class NullResiliencePolicy:
    """Default no-op policy used when Ticket 3 resilience features are not attached."""

    async def on_connection_opened(self, ctrl: CoordinatorControl) -> None:
        return None

    async def on_connection_closed(self, ctrl: CoordinatorControl, reason: str) -> None:
        return None

    async def on_user_speech(self, ctrl: CoordinatorControl, event: InputTranscriptEvent) -> None:
        return None

    async def on_assistant_speech(
        self, ctrl: CoordinatorControl, event: OutputTranscriptEvent
    ) -> None:
        return None

    async def on_playback_done(self, ctrl: CoordinatorControl) -> None:
        return None

    async def on_barge_in(self, ctrl: CoordinatorControl, *, source: str) -> None:
        return None

    async def on_utterance_settled(
        self,
        ctrl: CoordinatorControl,
        text: str,
        *,
        is_aside: bool,
        delegation_id: str | None,
    ) -> bool:
        return False

    async def on_delegation_started(
        self, ctrl: CoordinatorControl, delegation: SettledDelegation
    ) -> None:
        return None

    async def on_delegation_completed(
        self, ctrl: CoordinatorControl, delegation_id: str, reply_text: str
    ) -> None:
        return None

    async def on_hermes_event(self, ctrl: CoordinatorControl, event: HermesEvent) -> None:
        return None

    async def on_server_request(
        self, ctrl: CoordinatorControl, request: HermesServerRequest
    ) -> None:
        return None


def _classify_alert(exc: BaseException) -> AlertCode:
    msg = str(exc).lower()
    if isinstance(exc, SubscriptionAuthError):
        if "quota" in msg or "429" in msg or "limit" in msg:
            return "quota_exceeded"
        return "subscription_unavailable"
    if isinstance(exc, HermesRpcError):
        if exc.code == 429 or "quota" in msg or "rate limit" in msg or "limit reached" in msg:
            return "quota_exceeded"
        if exc.code in (401, 403) or "subscription" in msg:
            return "subscription_unavailable"
        return "voice_error"
    if isinstance(exc, (VoiceConnectionError, ProtocolViolationError)):
        if "quota" in msg or "429" in msg:
            return "quota_exceeded"
        return "voice_error"
    return "voice_error"


def _safe_alert_message(code: AlertCode) -> str:
    """Return a safe user-facing alert message without exposing internal URLs or tokens."""
    if code == "subscription_unavailable":
        return "Hermes GPT-Live voice service is unavailable or unauthorized."
    if code == "quota_exceeded":
        return "GPT-Live voice quota or rate limit was exceeded. Please try again later."
    return "The voice connection encountered an error. Please try waking again."


@dataclass
class _ActiveCall:
    room_id: str
    device_id: str | None
    sink: RoomTransportSink
    pre_connect_buffer: PreConnectAudioBuffer
    accumulator: UtteranceAccumulator
    speaker_audio_buffer: PreConnectAudioBuffer = field(
        default_factory=lambda: PreConnectAudioBuffer(max_duration_s=3.0)
    )
    last_speaker_match: SpeakerMatchResult | None = None
    call_id: int = 0
    state: RoomCallState = "connecting"
    voice_conn: LiveVoiceConnection | None = None
    session_handle: RoomSessionHandle | None = None
    speech_generation: int = 0
    active_turn_seq: int = 0
    active_delegation_id: str | None = None
    active_execution_generation: int | None = None
    assistant_streaming_started: bool = False
    interrupted_next_prompt: bool = False
    closed: bool = False
    connect_task: asyncio.Task[None] | None = None
    voice_event_task: asyncio.Task[None] | None = None
    audio_downlink_task: asyncio.Task[None] | None = None
    hermes_turn_task: asyncio.Task[None] | None = None


class _CallControlAdapter:
    """Implements ``CoordinatorControl`` backed by a specific ``_ActiveCall``."""

    def __init__(self, coordinator: VoiceCoordinator, call: _ActiveCall) -> None:
        self._coordinator = coordinator
        self._call = call

    @property
    def call_id(self) -> int:
        return self._call.call_id

    @property
    def room_id(self) -> str:
        return self._call.room_id

    @property
    def device_id(self) -> str | None:
        return self._call.device_id

    @property
    def hermes_session_id(self) -> str | None:
        return self._call.session_handle.hermes_session_id if self._call.session_handle else None

    @property
    def stored_session_id(self) -> str | None:
        return self._call.session_handle.stored_session_id if self._call.session_handle else None

    @property
    def active_delegation_id(self) -> str | None:
        return self._call.active_delegation_id

    @property
    def has_pending_delegation(self) -> bool:
        return self._call.accumulator.has_pending_delegation

    @property
    def execution_generation(self) -> int | None:
        return self._call.active_execution_generation

    @property
    def speech_generation(self) -> int:
        return self._call.speech_generation

    @property
    def state(self) -> RoomCallState:
        return self._call.state

    @property
    def hermes(self) -> HermesClient:
        return self._coordinator.hermes

    def send_speakable(
        self,
        text: str,
        *,
        delegation_id: str | None = None,
        generation: int | None = None,
    ) -> bool:
        return self._coordinator._send_voice_text(
            self._call,
            text,
            channel="speakable",
            delegation_id=delegation_id,
            generation=generation,
        )

    def send_commentary(
        self,
        text: str,
        *,
        delegation_id: str | None = None,
        generation: int | None = None,
    ) -> bool:
        return self._coordinator._send_voice_text(
            self._call,
            text,
            channel="commentary",
            delegation_id=delegation_id,
            generation=generation,
        )

    async def emit_alert(self, code: AlertCode, message: str) -> None:
        await self._coordinator._send_json(
            self._call.sink, {"type": "alert", "code": code, "message": message}
        )

    async def emit_state(self, state: RoomCallState) -> None:
        await self._coordinator._set_state(self._call, state)

    async def flush_playback(self) -> None:
        if self._call.voice_conn is not None:
            self._call.voice_conn.clear_output_audio()
        await self._coordinator._send_json(self._call.sink, {"type": "playback_flush"})

    async def hangup(self, reason: str = "policy_hangup") -> None:
        await self._coordinator.hangup(self._call.room_id, reason=reason)

    async def switch_hermes_session(self, handle: RoomSessionHandle) -> None:
        await self._coordinator._switch_hermes_session(self._call, handle)

    def clear_pending_utterances(self) -> None:
        self._call.accumulator.clear_pending_fragments()


class VoiceCoordinator:
    """Orchestrates a room's Live voice connection, pre-connect buffer, delegation & barge-in."""

    def __init__(
        self,
        config: BridgeConfig,
        hermes: HermesClient,
        voice_engine: VoiceEngine,
        *,
        room_provider: RoomSessionProvider | None = None,
        resilience_policy: ResiliencePolicy | None = None,
        device_registry: Any | None = None,
        speaker_matcher: HouseholdSpeakerMatcher | None = None,
        delegation_settle_s: float = DEFAULT_DELEGATION_SETTLE_S,
        delegation_hold_max_s: float = DEFAULT_DELEGATION_HOLD_MAX_S,
        aside_settle_s: float | None = None,
        preconnect_max_duration_s: float = DEFAULT_PRECONNECT_MAX_DURATION_S,
    ) -> None:
        from hermes_voice_bridge.admin.registry import DeviceRegistry

        self._config = config
        self._hermes = hermes
        self._voice_engine = voice_engine
        self._room_provider: RoomSessionProvider = room_provider or DefaultRoomSessionProvider()
        self._policy: ResiliencePolicy = resilience_policy or NullResiliencePolicy()
        self._device_registry: DeviceRegistry = device_registry or DeviceRegistry(
            stale_after_s=config.admin_telemetry_stale_s
        )
        self._speaker_matcher: HouseholdSpeakerMatcher = (
            speaker_matcher or HouseholdSpeakerMatcher()
        )

        self._delegation_settle_s = delegation_settle_s
        self._delegation_hold_max_s = delegation_hold_max_s
        self._aside_settle_s = aside_settle_s
        self._preconnect_max_duration_s = preconnect_max_duration_s

        self._rooms: dict[str, tuple[RoomTransportSink, str | None]] = {}
        self._sink_to_device_id: dict[int, str] = {}
        self._active_call: _ActiveCall | None = None
        self._next_call_id: int = 0
        self._wake_lock = asyncio.Lock()
        self._voice_preview_lock = asyncio.Lock()
        self._voice_preview_cache: dict[tuple[str, str, str], bytes] = {}
        self._unsub_server_requests: list[Callable[[], None]] = []
        self._server_request_hooks_installed = False

    @property
    def config(self) -> BridgeConfig:
        return self._config

    @property
    def hermes(self) -> HermesClient:
        return self._hermes

    @property
    def voice_engine(self) -> VoiceEngine:
        return self._voice_engine

    @property
    def room_provider(self) -> RoomSessionProvider:
        return self._room_provider

    @property
    def resilience_policy(self) -> ResiliencePolicy:
        return self._policy

    @property
    def device_registry(self) -> Any:
        return self._device_registry

    @property
    def speaker_matcher(self) -> HouseholdSpeakerMatcher:
        return self._speaker_matcher

    def get_hermes_settings(self) -> dict[str, Any]:
        """Return sanitized Hermes gateway settings (never exposes the session token)."""
        return {
            "hermes_base_url": self._config.hermes_base_url,
            "hermes_profile": self._config.hermes_profile or "",
            "inject_developer_persona": bool(self._config.inject_developer_persona),
            "developer_persona": self._config.developer_persona or DEFAULT_DEVELOPER_PERSONA,
            "developer_persona_is_custom": bool(self._config.developer_persona),
            "default_developer_persona": DEFAULT_DEVELOPER_PERSONA,
            "hermes_session_token_configured": bool(self._config.hermes_session_token),
        }

    async def update_hermes_settings(
        self,
        *,
        hermes_base_url: str | None = None,
        hermes_profile: str | None = None,
        hermes_session_token: str | None = None,
        inject_developer_persona: bool | None = None,
        developer_persona: str | None = None,
    ) -> dict[str, Any]:
        """Update Hermes connection settings live and persist them cleanly."""
        updates: dict[str, Any] = {}
        if hermes_base_url is not None:
            updates["hermes_base_url"] = hermes_base_url
        if hermes_profile is not None:
            updates["hermes_profile"] = hermes_profile.strip() or None
        if hermes_session_token is not None and hermes_session_token.strip():
            updates["hermes_session_token"] = hermes_session_token.strip()
        if inject_developer_persona is not None:
            updates["inject_developer_persona"] = bool(inject_developer_persona)
        if developer_persona is not None:
            cleaned_persona = developer_persona.strip()
            # Blank or identical to built-in default resets to default so future default
            # improvements apply cleanly unless explicitly customized.
            if not cleaned_persona or cleaned_persona == DEFAULT_DEVELOPER_PERSONA.strip():
                updates["developer_persona"] = None
            else:
                updates["developer_persona"] = cleaned_persona

        old_config = self._config
        new_config = replace(self._config, **updates) if updates else self._config
        self._config = new_config
        self._voice_preview_cache.clear()

        connection_changed = (
            new_config.hermes_base_url != old_config.hermes_base_url
            or new_config.hermes_profile != old_config.hermes_profile
            or new_config.hermes_session_token != old_config.hermes_session_token
        )
        if connection_changed:
            hermes_updater = getattr(self._hermes, "update_config", None)
            if callable(hermes_updater):
                res = hermes_updater(new_config)
                if asyncio.iscoroutine(res):
                    await res

        engine_updater = getattr(self._voice_engine, "update_config", None)
        if callable(engine_updater):
            engine_updater(new_config)

        if "hermes_session_token" in updates:
            save_tok = getattr(self._device_registry, "save_hermes_token", None)
            if callable(save_tok):
                save_tok(new_config.hermes_session_token)

        sanitized = self.get_hermes_settings()
        persist = getattr(self._device_registry, "persist_state", None)
        if callable(persist):
            persist(hermes=sanitized)
        await self._device_registry.notify_event("hermes_settings_updated", {"hermes": sanitized})
        return sanitized

    async def update_gpt_live_voice(self, voice: str) -> str:
        """Update ``voice.gpt_live.voice`` on the connected Hermes profile."""
        normalized = normalize_gpt_live_voice(voice)
        await self._hermes.update_gpt_live_voice(normalized)
        await self._device_registry.notify_event(
            "gpt_live_voice_updated", {"voice": normalized}
        )
        return normalized

    async def preview_gpt_live_voice(
        self,
        voice: str,
        *,
        start_timeout_s: float = 10.0,
        max_duration_s: float = 8.0,
        end_silence_s: float = 0.7,
        refresh: bool = False,
    ) -> tuple[bytes, bool]:
        """Generate or return a cached in-memory WAV preview for a Hermes GPT-Live voice.

        Opens a short headless GPT-Live session with ``VOICE_PREVIEW_TEXT``. If the requested
        voice differs from the profile's currently saved voice, temporarily updates Hermes
        during the SDP handshake and restores the original voice immediately afterward.
        Returns ``(wav_bytes, from_cache)``. Zero audio is written to disk.
        """
        normalized = normalize_gpt_live_voice(voice)
        async with self._voice_preview_lock:
            cache_key = (
                self._config.hermes_base_url,
                self._config.hermes_profile or "",
                normalized,
            )
            if not refresh and cache_key in self._voice_preview_cache:
                return self._voice_preview_cache[cache_key], True

            status = await self._voice_engine.check_preflight()
            engine_status = status.engines.get("gpt-live") or status.engines.get("gpt_live")
            if engine_status is None and status.engines:
                engine_status = next(iter(status.engines.values()))
            raw_current = (
                (engine_status.voice or "").strip()
                if engine_status is not None and engine_status.voice
                else ""
            )
            try:
                original_voice = normalize_gpt_live_voice(raw_current) if raw_current else ""
            except ValueError:
                original_voice = ""
            swapped_voice = normalized != original_voice

            if swapped_voice:
                await self._hermes.update_gpt_live_voice(normalized)

            conn: LiveVoiceConnection | None = None
            try:
                conn = await self._voice_engine.connect(
                    VoiceSessionContext(
                        room_name="voice-preview",
                        device_id="admin-preview",
                        developer_persona=VOICE_PREVIEW_PERSONA,
                    )
                )
            finally:
                if swapped_voice:
                    try:
                        await self._hermes.update_gpt_live_voice(original_voice)
                    except Exception:
                        logger.warning(
                            "Failed to restore original Hermes GPT-Live voice %r after preview",
                            original_voice,
                            exc_info=True,
                        )

            try:
                wav_bytes = await self._capture_voice_preview_wav(
                    conn,
                    start_timeout_s=start_timeout_s,
                    max_duration_s=max_duration_s,
                    end_silence_s=end_silence_s,
                )
            finally:
                await conn.close()

            while len(self._voice_preview_cache) >= _VOICE_PREVIEW_CACHE_MAX:
                oldest_key = next(iter(self._voice_preview_cache))
                del self._voice_preview_cache[oldest_key]
            self._voice_preview_cache[cache_key] = wav_bytes
            return wav_bytes, False

    async def _capture_voice_preview_wav(
        self,
        conn: LiveVoiceConnection,
        *,
        start_timeout_s: float,
        max_duration_s: float,
        end_silence_s: float,
    ) -> bytes:
        """Speak ``VOICE_PREVIEW_TEXT`` on an open live connection and capture one WAV clip."""
        # Wait briefly for SessionStartedEvent if the peer sends one before accepting appends.
        start_wait_deadline = time.monotonic() + min(0.8, start_timeout_s)
        while True:
            rem = start_wait_deadline - time.monotonic()
            if rem <= 0:
                break
            try:
                ev = await conn.next_event(timeout_s=rem)
            except TimeoutError:
                break
            if isinstance(ev, SessionStartedEvent):
                break
            if isinstance(ev, WireErrorEvent):
                raise VoiceConnectionError(
                    f"Voice preview failed ({ev.code or 'wire_error'}): {ev.message}"
                )
            if isinstance(ev, SessionClosedEvent):
                raise VoiceConnectionError(
                    f"Voice preview session closed early ({ev.reason or 'closed'})."
                )

        try:
            conn.pause_input_audio()
        except Exception:
            pass
        conn.send_speakable(VOICE_PREVIEW_TEXT, delegation_id=None)

        wire_error: str | None = None
        session_closed = asyncio.Event()

        async def _watch_events() -> None:
            nonlocal wire_error
            try:
                while True:
                    ev = await conn.next_event()
                    if isinstance(ev, WireErrorEvent):
                        wire_error = f"{ev.code or 'wire_error'}: {ev.message}"
                        session_closed.set()
                        return
                    if isinstance(ev, SessionClosedEvent):
                        session_closed.set()
                        return
            except asyncio.CancelledError:
                return

        watcher = asyncio.create_task(_watch_events(), name="voice-preview-events")
        collected = bytearray()
        speech_started = False
        trailing_silence_bytes = 0
        min_speech_bytes = int(0.35 * BYTES_PER_SECOND_PCM16)
        end_silence_bytes = max(AUDIO_SAMPLE_WIDTH, int(end_silence_s * BYTES_PER_SECOND_PCM16))
        tail_keep_bytes = int(0.15 * BYTES_PER_SECOND_PCM16)
        tail_keep_bytes -= tail_keep_bytes % AUDIO_SAMPLE_WIDTH
        max_bytes = max(AUDIO_SAMPLE_WIDTH, int(max_duration_s * BYTES_PER_SECOND_PCM16))
        start_deadline = time.monotonic() + start_timeout_s

        try:
            while len(collected) < max_bytes:
                if not speech_started:
                    remaining = start_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    wait_s = min(0.5, remaining)
                else:
                    wait_s = end_silence_s

                try:
                    pcm = await conn.next_output_audio(timeout_s=wait_s)
                except TimeoutError:
                    if speech_started or session_closed.is_set():
                        break
                    continue

                if not pcm:
                    continue
                usable = len(pcm) - (len(pcm) % AUDIO_SAMPLE_WIDTH)
                if usable <= 0:
                    continue

                peak = int(np.max(np.abs(np.frombuffer(pcm[:usable], dtype="<i2"))))
                if not speech_started:
                    if peak <= _VOICE_PREVIEW_SILENCE_PEAK:
                        if session_closed.is_set():
                            break
                        continue
                    speech_started = True
                    collected.extend(pcm[:usable])
                    trailing_silence_bytes = 0
                else:
                    collected.extend(pcm[:usable])
                    if peak <= _VOICE_PREVIEW_SILENCE_PEAK:
                        trailing_silence_bytes += usable
                        if (
                            trailing_silence_bytes >= end_silence_bytes
                            and len(collected) >= min_speech_bytes
                        ):
                            trim = max(0, trailing_silence_bytes - tail_keep_bytes)
                            trim -= trim % AUDIO_SAMPLE_WIDTH
                            if trim > 0 and trim < len(collected):
                                del collected[-trim:]
                            break
                    else:
                        trailing_silence_bytes = 0
        finally:
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass

        if not collected:
            if wire_error:
                raise VoiceConnectionError(f"Voice preview error: {wire_error}")
            raise VoiceConnectionError(
                "Timed out waiting for voice preview audio from GPT-Live."
            )

        return _encode_pcm16_wav(bytes(collected))

    def get_timeout_settings(self) -> dict[str, float]:
        """Return the two independent timeout settings (Live voice silence & Room inactivity)."""
        silence = getattr(self._policy, "silence_timeout_s", self._config.silence_timeout_s)
        inactivity = getattr(
            self._room_provider, "inactivity_timeout_s", self._config.room_inactivity_timeout_s
        )
        return {
            "silence_timeout_s": float(silence),
            "room_inactivity_timeout_s": float(inactivity),
        }

    async def update_timeout_settings(
        self,
        *,
        silence_timeout_s: float | None = None,
        room_inactivity_timeout_s: float | None = None,
    ) -> dict[str, float]:
        """Update Live voice silence timer and/or Room inactivity window independently."""
        if silence_timeout_s is not None:
            setter = getattr(self._policy, "set_silence_timeout_s", None)
            if callable(setter):
                setter(float(silence_timeout_s))
            else:
                if float(silence_timeout_s) <= 0:
                    raise ValueError("silence_timeout_s must be positive")
        if room_inactivity_timeout_s is not None:
            setter = getattr(self._room_provider, "set_inactivity_timeout_s", None)
            if callable(setter):
                setter(float(room_inactivity_timeout_s))
            else:
                if float(room_inactivity_timeout_s) <= 0:
                    raise ValueError("room_inactivity_timeout_s must be positive")
        updated = self.get_timeout_settings()
        persist = getattr(self._device_registry, "persist_state", None)
        if callable(persist):
            persist(timeouts=updated)
        await self._device_registry.notify_event("settings_updated", {"timeouts": updated})
        return updated

    @property
    def active_room_id(self) -> str | None:
        return self._active_call.room_id if self._active_call is not None else None

    @property
    def active_state(self) -> RoomCallState:
        return self._active_call.state if self._active_call is not None else "idle"

    @property
    def connected_rooms(self) -> list[str]:
        return sorted(self._rooms.keys())

    @property
    def active_preconnect_buffered_bytes(self) -> int:
        if self._active_call is None:
            return 0
        return self._active_call.pre_connect_buffer.buffered_bytes

    def _matches_call_session(
        self,
        call: _ActiveCall,
        incoming_session_id: str | None,
        *,
        expected_call_id: int | None = None,
    ) -> bool:
        """Strictly verify that ``incoming_session_id`` belongs to the currently attached active call."""
        if call.closed or self._active_call is not call:
            return False
        if expected_call_id is not None and call.call_id != expected_call_id:
            return False
        handle = call.session_handle
        if handle is None or not incoming_session_id:
            return False
        if incoming_session_id == handle.hermes_session_id:
            return True
        if handle.stored_session_id is not None and incoming_session_id == handle.stored_session_id:
            return True
        return False

    def get_rooms_snapshot(self) -> dict[str, dict[str, Any]]:
        """Return per-room connection, live state, and Room/Background conversation status."""
        room_ids: set[str] = set(self._rooms.keys())
        list_rooms_fn = getattr(self._room_provider, "list_active_rooms", None)
        if callable(list_rooms_fn):
            try:
                for st in list_rooms_fn(include_expired=True):
                    room_ids.add(st.room_id)
            except Exception:
                pass
        if self._active_call is not None:
            room_ids.add(self._active_call.room_id)

        summary_fn = getattr(self._room_provider, "get_room_summary", None)
        snapshot: dict[str, dict[str, Any]] = {}
        for rid in sorted(room_ids):
            attached = self._rooms.get(rid)
            is_live = (
                self._active_call is not None
                and not self._active_call.closed
                and self._active_call.room_id == rid
            )
            entry: dict[str, Any] = {
                "room_id": rid,
                "connected": attached is not None,
                "device_id": (
                    self._active_call.device_id
                    if is_live and self._active_call is not None
                    else (attached[1] if attached is not None else None)
                ),
                "live": is_live,
                "state": (
                    self._active_call.state
                    if is_live and self._active_call is not None
                    else "idle"
                ),
                "active_session_id": (
                    self._active_call.session_handle.stored_session_id
                    or self._active_call.session_handle.hermes_session_id
                    if is_live
                    and self._active_call is not None
                    and self._active_call.session_handle is not None
                    else None
                ),
                "has_active_conversation": is_live,
                "has_background_conversation": False,
                "background_expired": False,
                "other_active_rooms": [],
            }
            if callable(summary_fn):
                try:
                    summary = summary_fn(rid)
                    if isinstance(summary, dict):
                        entry.update(summary)
                except Exception:
                    pass
            snapshot[rid] = entry
        return snapshot

    async def _broadcast_room_status(self) -> None:
        if not self._rooms:
            return
        snapshot = self.get_rooms_snapshot()
        active_room_id = self.active_room_id
        active_state = self.active_state
        connected_rooms = self.connected_rooms
        for rid, (sink, _) in list(self._rooms.items()):
            payload: dict[str, Any] = {
                "type": "room_status",
                "room_id": rid,
                "active_room_id": active_room_id,
                "active_state": active_state,
                "connected_rooms": connected_rooms,
                "conversation": snapshot.get(rid, {}),
                "rooms": snapshot,
            }
            await self._send_json(sink, payload)

    def _install_server_request_hooks(self) -> None:
        if self._server_request_hooks_installed:
            return
        self._server_request_hooks_installed = True

        async def _handle_request(req: HermesServerRequest) -> dict[str, Any] | None:
            call = self._active_call
            if call is None or call.closed or call.session_handle is None:
                return None
            if not self._matches_call_session(call, req.session_id, expected_call_id=call.call_id):
                logger.debug(
                    "Isolating late/foreign %s request for session %s (active room=%s session=%s)",
                    req.method,
                    req.session_id,
                    call.room_id,
                    call.session_handle.hermes_session_id,
                )
                return None
            await self._policy.on_server_request(_CallControlAdapter(self, call), req)
            return None

        self._unsub_server_requests.append(
            self._hermes.on_server_request("approval", _handle_request)
        )
        self._unsub_server_requests.append(
            self._hermes.on_server_request("clarify", _handle_request)
        )

    async def attach_room(
        self,
        room_id: str,
        sink: RoomTransportSink,
        *,
        device_id: str | None = None,
        display_name: str | None = None,
        paired: bool = True,
        report_telemetry: bool = True,
    ) -> None:
        """Attach a connected room client transport sink."""
        self._rooms[room_id] = (sink, device_id)
        effective_device_id = device_id or f"{room_id}-device"
        self._sink_to_device_id[id(sink)] = effective_device_id
        current_state: RoomCallState = (
            self._active_call.state
            if self._active_call is not None and self._active_call.sink is sink
            else "idle"
        )
        record = await self._device_registry.register_connection(
            effective_device_id,
            sink,
            room_id=room_id,
            display_name=display_name or effective_device_id,
            paired=paired,
            initial_state="listening" if current_state == "connecting" else current_state,
            report_telemetry=report_telemetry,
        )
        # Keep authoritative room mapping synchronized if an existing paired device reconnected.
        effective_room = record.room_id or room_id
        if effective_room != room_id and self._rooms.get(room_id, (None, None))[0] is sink:
            del self._rooms[room_id]
        self._rooms[effective_room] = (sink, device_id)
        await self._send_json(
            sink,
            {
                "type": "state",
                "state": current_state,
                "room_id": effective_room,
                "active_room_id": self.active_room_id,
            },
        )
        await self._broadcast_room_status()

    async def detach_room(self, room_id: str, sink: RoomTransportSink | None = None) -> None:
        """Detach a room client transport sink and close its live voice connection if active."""
        device_id_to_unregister: str | None = None
        freed_rooms: list[str] = []
        async with self._wake_lock:
            if sink is not None:
                device_id_to_unregister = self._sink_to_device_id.pop(id(sink), None)
            existing = self._rooms.get(room_id)
            if existing is not None and (sink is None or existing[0] is sink):
                if device_id_to_unregister is None:
                    device_id_to_unregister = existing[1] or f"{room_id}-device"
                del self._rooms[room_id]
                freed_rooms.append(room_id)
            elif sink is not None:
                # If the device was reassigned to another room, remove that room entry too.
                for rid, (room_sink, rid_dev) in list(self._rooms.items()):
                    if room_sink is sink:
                        if device_id_to_unregister is None:
                            device_id_to_unregister = rid_dev or f"{rid}-device"
                        del self._rooms[rid]
                        freed_rooms.append(rid)

            if self._active_call is not None and (
                (sink is not None and self._active_call.sink is sink)
                or (sink is None and self._active_call.room_id == room_id)
            ):
                await self._teardown_call(self._active_call, reason="client_disconnected")
        if device_id_to_unregister is not None:
            await self._device_registry.unregister_connection(device_id_to_unregister, sink=sink)
        # If another connected paired speaker remains in any freed room, restore its mapping.
        for rid in freed_rooms:
            if rid not in self._rooms:
                remaining = self._device_registry.find_connected_device_for_room(rid, exclude_sink=sink)
                if remaining is not None and remaining.sink is not None:
                    self._rooms[rid] = (remaining.sink, remaining.device_id)
        await self._broadcast_room_status()

    async def attach_device(
        self,
        device_id: str,
        sink: RoomTransportSink,
        *,
        room_id: str | None = None,
        display_name: str | None = None,
        paired: bool = False,
        report_telemetry: bool = True,
    ) -> Any:
        """Attach a speaker device transport (discovered/unpaired or paired)."""
        self._sink_to_device_id[id(sink)] = device_id
        record = await self._device_registry.register_connection(
            device_id,
            sink,
            room_id=room_id,
            display_name=display_name or device_id,
            paired=paired,
            initial_state="idle",
            report_telemetry=report_telemetry,
        )
        if record.paired and record.room_id:
            self._rooms[record.room_id] = (sink, device_id)
            await self._broadcast_room_status()
        return record

    async def detach_device(self, device_id: str, sink: RoomTransportSink | None = None) -> None:
        """Detach a speaker device transport and clean up any room attachment."""
        freed_rooms: list[str] = []
        async with self._wake_lock:
            if sink is not None:
                self._sink_to_device_id.pop(id(sink), None)
            for rid, (room_sink, rid_dev) in list(self._rooms.items()):
                if (sink is not None and room_sink is sink) or (
                    sink is None and rid_dev == device_id
                ):
                    del self._rooms[rid]
                    freed_rooms.append(rid)
            if self._active_call is not None and (
                (sink is not None and self._active_call.sink is sink)
                or (sink is None and self._active_call.device_id == device_id)
            ):
                await self._teardown_call(self._active_call, reason="client_disconnected")
        await self._device_registry.unregister_connection(device_id, sink=sink)
        for rid in freed_rooms:
            if rid not in self._rooms:
                remaining = self._device_registry.find_connected_device_for_room(rid, exclude_sink=sink)
                if remaining is not None and remaining.sink is not None:
                    self._rooms[rid] = (remaining.sink, remaining.device_id)
        await self._broadcast_room_status()

    async def pair_device(
        self,
        device_id: str,
        *,
        room_id: str | None = None,
        display_name: str | None = None,
    ) -> tuple[Any, bool]:
        """Pair a discovered speaker and optionally bind it to ``room_id``."""
        existing = self._device_registry.get_device(device_id)
        if existing is None:
            raise KeyError(f"Unknown device: {device_id}")

        cleaned_room = room_id.strip() if isinstance(room_id, str) and room_id.strip() else None
        if existing.paired and cleaned_room is not None and existing.room_id != cleaned_room:
            if display_name and display_name.strip():
                existing.display_name = display_name.strip()
            return await self.reassign_device_room(device_id, cleaned_room)

        record, delivered = await self._device_registry.pair_device(
            device_id, room_id=cleaned_room, display_name=display_name
        )
        if record.connected and record.sink is not None and record.room_id:
            async with self._wake_lock:
                self._rooms[record.room_id] = (record.sink, device_id)
            await self._broadcast_room_status()
        return record, delivered

    async def reassign_device_room(self, device_id: str, new_room_id: str) -> tuple[Any, bool]:
        """Move ONLY ``device_id`` to ``new_room_id`` without affecting any other speaker."""
        cleaned_room = new_room_id.strip()
        if not cleaned_room:
            raise ValueError("room_id must be non-empty")

        async with self._wake_lock:
            existing = self._device_registry.get_device(device_id)
            if existing is None:
                raise KeyError(f"Unknown device: {device_id}")
            old_room_id = existing.room_id
            sink = existing.sink

            # Tear down any active call for this device BEFORE updating its authoritative room_id.
            if (
                self._active_call is not None
                and old_room_id != cleaned_room
                and (
                    (sink is not None and self._active_call.sink is sink)
                    or self._active_call.device_id == device_id
                )
            ):
                await self._teardown_call(self._active_call, reason="room_reassigned")

            record, old_room_id, delivered = await self._device_registry.assign_room(
                device_id, cleaned_room
            )
            sink = record.sink

            if (
                old_room_id
                and old_room_id != record.room_id
                and old_room_id in self._rooms
                and sink is not None
                and self._rooms[old_room_id][0] is sink
            ):
                del self._rooms[old_room_id]
                remaining = self._device_registry.find_connected_device_for_room(
                    old_room_id, exclude_sink=sink
                )
                if remaining is not None and remaining.sink is not None:
                    self._rooms[old_room_id] = (remaining.sink, remaining.device_id)

            if record.connected and sink is not None and record.room_id:
                self._rooms[record.room_id] = (sink, device_id)

        await self._broadcast_room_status()
        return record, delivered

    async def wake(
        self,
        room_id: str,
        *,
        device_id: str | None = None,
        sink: RoomTransportSink | None = None,
    ) -> None:
        """Initiate a Live voice connection for ``room_id`` and start pre-connect audio buffering.

        Enforces a single active Live voice connection at a time: waking another room cleanly
        closes the previous room's Live voice connection (``reason="switched_room"``) without
        calling ``session.interrupt`` on any in-flight Hermes turn in that room.
        """
        async with self._wake_lock:
            if sink is not None:
                registered_dev_id = self._sink_to_device_id.get(id(sink))
                if registered_dev_id:
                    rec = self._device_registry.get_device(registered_dev_id)
                    if rec is not None and rec.room_id:
                        room_id = rec.room_id
                effective_sink = sink
                attached_device_id = registered_dev_id or device_id
                room_entry = self._rooms.get(room_id)
                if room_entry is None:
                    self._rooms[room_id] = (sink, attached_device_id)
            else:
                room_entry = self._rooms.get(room_id)
                if room_entry is None:
                    raise VoiceConnectionError(f"Room {room_id!r} is not attached")
                effective_sink, attached_device_id = room_entry
            effective_device_id = device_id or attached_device_id or f"{room_id}-device"

            if self._active_call is not None:
                if (
                    self._active_call.room_id == room_id
                    and self._active_call.sink is effective_sink
                    and not self._active_call.closed
                ):
                    # Already connecting or live on this speaker in this room.
                    return
                await self._teardown_call(self._active_call, reason="switched_room")

            accumulator = UtteranceAccumulator(
                voice_context_max_chars=self._config.voice_context_max_chars,
                delegation_settle_s=self._delegation_settle_s,
                delegation_hold_max_s=self._delegation_hold_max_s,
                aside_settle_s=self._aside_settle_s,
            )
            pre_connect_buffer = PreConnectAudioBuffer(
                max_duration_s=self._preconnect_max_duration_s
            )
            self._next_call_id += 1
            call = _ActiveCall(
                room_id=room_id,
                device_id=effective_device_id,
                sink=effective_sink,
                pre_connect_buffer=pre_connect_buffer,
                accumulator=accumulator,
                call_id=self._next_call_id,
                state="connecting",
            )
            self._active_call = call
            await self._device_registry.update_device_state(
                effective_device_id,
                "connecting",
                capture_mode="local_buffering",
                bridge_sending_to_cloud=False,
            )
            await self._send_json(
                effective_sink,
                {
                    "type": "state",
                    "state": "connecting",
                    "room_id": room_id,
                    "active_room_id": room_id,
                },
            )
            await self._broadcast_room_status()

            call.connect_task = asyncio.create_task(
                self._connect_call(call),
                name=f"voice-connect-{room_id}",
            )

    def push_room_audio(
        self,
        room_id: str,
        pcm_bytes: bytes,
        *,
        sink: RoomTransportSink | None = None,
    ) -> int:
        """Route inbound 24 kHz mono PCM16 audio from a room client.

        While ``connecting``, frames enter the bounded ``PreConnectAudioBuffer``; once the
        Live voice connection is open, frames flow directly to ``LiveVoiceConnection.send_audio``.
        Ignored when ``idle`` (zero ambient audio transmitted before activation).
        """
        if not pcm_bytes:
            return 0
        call = self._active_call
        if call is None or call.closed or call.room_id != room_id:
            return 0
        if sink is not None and call.sink is not sink:
            return 0

        if self._speaker_matcher.is_active:
            call.speaker_audio_buffer.push(pcm_bytes)

        if call.voice_conn is None:
            return call.pre_connect_buffer.push(pcm_bytes)

        sent = call.voice_conn.send_audio(pcm_bytes)
        if sent > 0 and call.device_id:
            if self._device_registry.mark_cloud_audio_sent(call.device_id):
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(
                        self._device_registry.notify_device_updated(call.device_id),
                        name=f"admin-cloud-audio-{call.device_id}",
                    )
                except RuntimeError:
                    pass
        return sent

    async def handle_barge_in(
        self,
        room_id: str,
        *,
        source: str = "client_frame",
        sink: RoomTransportSink | None = None,
    ) -> None:
        """Handle an explicit barge-in signal from the room client."""
        call = self._active_call
        if call is None or call.closed or call.room_id != room_id:
            return
        if sink is not None and call.sink is not sink:
            return
        await self._perform_barge_in(call, source=source)

    async def handle_playback_done(
        self,
        room_id: str,
        *,
        sink: RoomTransportSink | None = None,
    ) -> None:
        """Handle ``playback_done`` from the room client after audio playback finishes."""
        call = self._active_call
        if call is None or call.closed or call.room_id != room_id:
            return
        if sink is not None and call.sink is not sink:
            return

        call.assistant_streaming_started = False
        if call.state == "speaking":
            next_state: RoomCallState = (
                "listening" if call.active_delegation_id is None else "thinking"
            )
            await self._set_state(call, next_state)

        await self._policy.on_playback_done(_CallControlAdapter(self, call))

    async def hangup(
        self,
        room_id: str,
        *,
        reason: str = "client_hangup",
        sink: RoomTransportSink | None = None,
    ) -> None:
        """Close the active Live voice connection for ``room_id`` without cancelling Hermes work."""
        async with self._wake_lock:
            call = self._active_call
            if call is None or call.room_id != room_id:
                return
            if sink is not None and call.sink is not sink:
                return
            await self._teardown_call(call, reason=reason)

    async def close(self) -> None:
        """Close any active Live voice connection and clean up hooks."""
        async with self._wake_lock:
            if self._active_call is not None:
                await self._teardown_call(self._active_call, reason="bridge_shutdown")
        for unsub in self._unsub_server_requests:
            unsub()
        self._unsub_server_requests.clear()
        self._server_request_hooks_installed = False

    async def _connect_call(self, call: _ActiveCall) -> None:
        voice_conn: LiveVoiceConnection | None = None
        try:
            self._install_server_request_hooks()
            if not self._hermes.is_ws_connected:
                await self._hermes.connect()

            if call.closed:
                return

            session_handle = await self._room_provider.resolve_session(
                self._hermes,
                call.room_id,
                device_id=call.device_id,
            )
            call.session_handle = session_handle

            if call.closed:
                return

            voice_context = VoiceSessionContext(
                room_name=call.room_id,
                device_id=call.device_id,
                history=list(session_handle.voice_history),
                developer_persona=self._config.developer_persona,
            )
            voice_conn = await self._voice_engine.connect(voice_context)

            if call.closed or self._active_call is not call:
                call.pre_connect_buffer.clear()
                await voice_conn.close()
                return

            # Atomically flush buffered pre-connect PCM16 in exact FIFO order BEFORE
            # exposing call.voice_conn so live audio never jumps ahead of buffered speech.
            buffered_chunks = call.pre_connect_buffer.drain()
            sent_cloud_audio = False
            for chunk in buffered_chunks:
                if voice_conn.send_audio(chunk) > 0:
                    sent_cloud_audio = True
            call.voice_conn = voice_conn
            if sent_cloud_audio and call.device_id:
                self._device_registry.mark_cloud_audio_sent(call.device_id)
                await self._device_registry.notify_device_updated(call.device_id)

            await self._broadcast_room_status()
            await self._set_state(call, "listening")
            await self._policy.on_connection_opened(_CallControlAdapter(self, call))

            call.voice_event_task = asyncio.create_task(
                self._run_voice_event_loop(call),
                name=f"voice-events-{call.room_id}",
            )
            call.audio_downlink_task = asyncio.create_task(
                self._run_downlink_audio_loop(call),
                name=f"voice-downlink-{call.room_id}",
            )
        except asyncio.CancelledError:
            call.pre_connect_buffer.clear()
            if voice_conn is not None:
                await voice_conn.close()
            raise
        except Exception as exc:
            safe_exc = sanitize_sensitive_text(str(exc), self._config.hermes_session_token)
            logger.warning(
                "Failed to open live voice connection for room %s: %s", call.room_id, safe_exc
            )
            call.pre_connect_buffer.clear()
            if voice_conn is not None:
                await voice_conn.close()
            code = _classify_alert(exc)
            if not call.closed:
                await self._send_json(
                    call.sink,
                    {"type": "alert", "code": code, "message": _safe_alert_message(code)},
                )
                await self._teardown_call(call, reason=code)

    async def _run_downlink_audio_loop(self, call: _ActiveCall) -> None:
        """Forward active downlink PCM16 speech to the room sink while gating idle WebRTC silence.

        Real GPT-Live WebRTC tracks emit continuous 20 ms low-level/all-zero PCM16 frames even
        while silent. Gating sustained silence (after a short hangover) prevents wasted WebSocket
        traffic, lets room clients detect playback completion, and synthesizes a fallback
        ``playback_done`` after sustained downlink silence so hardware calls never fail to start
        the post-playback silence hangup timer.
        """
        voice_conn = call.voice_conn
        if voice_conn is None:
            return
        silence_peak_threshold = 128  # ~ -48 dBFS; gates WebRTC Opus comfort noise & zero frames
        hangover_frames = 20  # 400 ms at 20 ms/frame so natural intra-sentence pauses & soft tails are never clipped
        fallback_playback_done_s = 2.0
        remaining_hangover = 0
        had_active_audio = False
        silent_since: float | None = None
        loop = asyncio.get_running_loop()
        try:
            while not call.closed and voice_conn.is_connected:
                try:
                    pcm = await voice_conn.next_output_audio(timeout_s=0.5)
                except TimeoutError:
                    if (
                        had_active_audio
                        and silent_since is not None
                        and call.state == "speaking"
                        and (loop.time() - silent_since) >= fallback_playback_done_s
                    ):
                        had_active_audio = False
                        silent_since = None
                        await self.handle_playback_done(call.room_id, sink=call.sink)
                    continue

                if not pcm or call.closed:
                    continue
                if call.sink.is_closed:
                    break

                usable = len(pcm) - (len(pcm) % AUDIO_SAMPLE_WIDTH)
                if usable > 0:
                    peak = int(np.max(np.abs(np.frombuffer(pcm[:usable], dtype="<i2"))))
                else:
                    peak = 0

                if peak > silence_peak_threshold:
                    remaining_hangover = hangover_frames
                    had_active_audio = True
                    silent_since = None
                elif remaining_hangover > 0:
                    remaining_hangover -= 1
                    if remaining_hangover == 0:
                        silent_since = loop.time()
                else:
                    if had_active_audio:
                        if silent_since is None:
                            silent_since = loop.time()
                        elif (
                            call.state == "speaking"
                            and (loop.time() - silent_since) >= fallback_playback_done_s
                        ):
                            had_active_audio = False
                            silent_since = None
                            await self.handle_playback_done(call.room_id, sink=call.sink)
                    continue

                await call.sink.send_audio(pcm)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            if not call.closed:
                logger.debug("Downlink audio loop ended for room %s: %s", call.room_id, exc)

    async def _run_voice_event_loop(self, call: _ActiveCall) -> None:
        voice_conn = call.voice_conn
        if voice_conn is None:
            return
        try:
            while not call.closed:
                timeout = call.accumulator.time_until_next_deadline()
                if timeout is not None and timeout <= 0.0:
                    await self._process_settled_utterance(call)
                    continue

                try:
                    event = await voice_conn.next_event(timeout_s=timeout)
                except TimeoutError:
                    await self._process_settled_utterance(call)
                    continue

                await self._handle_voice_event(call, event)

                # Dispatch immediately when settle timeout is 0s.
                after_timeout = call.accumulator.time_until_next_deadline()
                if after_timeout is not None and after_timeout <= 0.0:
                    await self._process_settled_utterance(call)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            if not call.closed:
                safe_exc = sanitize_sensitive_text(str(exc), self._config.hermes_session_token)
                logger.warning("Voice event loop error for room %s: %s", call.room_id, safe_exc)
                code = _classify_alert(exc)
                await self._send_json(
                    call.sink,
                    {"type": "alert", "code": code, "message": _safe_alert_message(code)},
                )
                await self._teardown_call(call, reason="voice_error")

    async def _handle_voice_event(self, call: _ActiveCall, event: Any) -> None:
        if isinstance(event, SessionStartedEvent):
            return

        if isinstance(event, InputTranscriptEvent):
            stripped = event.text.strip()
            if stripped:
                has_speech_chars = any(ch.isalnum() for ch in stripped)
                # Barge-in only on substantive speech tokens — trailing punctuation tokens
                # (e.g. a lone "." emitted 50 ms after the Voice starts replying) must NEVER
                # flush playback or cancel an in-flight farewell classification.
                if has_speech_chars and (
                    call.state == "speaking" or call.assistant_streaming_started
                ):
                    await self._perform_barge_in(call, source="input_transcript")

                call.accumulator.add_input_fragment(event)
                await self._send_json(
                    call.sink,
                    {"type": "transcript", "speaker": "user", "text": event.text},
                )
                if has_speech_chars:
                    await self._policy.on_user_speech(_CallControlAdapter(self, call), event)
            return

        if isinstance(event, OutputTranscriptEvent):
            if event.text.strip():
                call.accumulator.add_output_fragment(event)
                await self._set_state(call, "speaking")
                await self._send_json(
                    call.sink,
                    {"type": "transcript", "speaker": "assistant", "text": event.text},
                )
                await self._policy.on_assistant_speech(_CallControlAdapter(self, call), event)
            return

        if isinstance(event, DelegationCreatedEvent):
            call.accumulator.on_delegation_created(event.delegation_id)
            return

        if isinstance(event, WireErrorEvent):
            err_code_lower = (event.code or "").lower()
            if err_code_lower == "context_injection_incomplete":
                return
            code = _classify_alert(VoiceConnectionError(f"{event.code or ''}: {event.message}"))
            await self._send_json(
                call.sink,
                {
                    "type": "alert",
                    "code": code,
                    "message": _safe_alert_message(code),
                },
            )
            is_terminal = code in ("quota_exceeded", "subscription_unavailable") or err_code_lower in (
                "quota_exceeded",
                "rate_limit_exceeded",
                "insufficient_quota",
                "unauthorized",
                "forbidden",
                "protocol_violation",
            )
            if is_terminal:
                await self._teardown_call(call, reason=code)
            return

        if isinstance(event, SessionClosedEvent):
            await self._teardown_call(call, reason=event.reason or "voice_closed")

    async def _process_settled_utterance(self, call: _ActiveCall) -> None:
        room_header = self._build_room_header(call)
        settled = call.accumulator.poll_due(room_header=room_header)
        if settled is None or call.closed:
            return

        ctrl = _CallControlAdapter(self, call)

        if isinstance(settled, SettledDelegation):
            consumed = await self._policy.on_utterance_settled(
                ctrl,
                settled.prompt,
                is_aside=False,
                delegation_id=settled.delegation_id,
            )
            if consumed:
                call.accumulator.set_active_delegation(call.active_delegation_id)
                return
            routed = await self._maybe_handle_room_routing(call, settled)
            if routed:
                return
            await self._start_delegation(call, settled)
            return

        if isinstance(settled, SettledAside):
            consumed = await self._policy.on_utterance_settled(
                ctrl,
                settled.text,
                is_aside=True,
                delegation_id=settled.active_delegation_id,
            )
            if consumed:
                return
            await self._steer_active_delegation(call, settled)

    def _build_room_header(self, call: _ActiveCall) -> str:
        if call.session_handle is not None:
            return self._room_provider.build_room_context(
                call.session_handle,
                room_id=call.room_id,
                device_id=call.device_id,
            )
        parts = [f"Room: {call.room_id}"]
        if call.device_id:
            parts.append(f"Device: {call.device_id}")
        return " | ".join(parts)

    def _format_session_switch_commentary(
        self,
        handle: RoomSessionHandle,
        *,
        action: Literal["handoff", "return_background"],
        source_room: str | None = None,
    ) -> str:
        """Build a concise context note for GPT-Live after switching Hermes Room conversations."""
        location = (
            f"room {handle.room_id} (device {handle.device_id})"
            if handle.device_id
            else f"room {handle.room_id}"
        )
        if action == "handoff" and source_room:
            header = (
                f"Context update: Handoff completed from {source_room} to {location}. "
                f"You are now continuing the Room conversation originally started in {source_room}, "
                f"with active room context set to {location}."
            )
        else:
            header = (
                f"Context update: Returned to the previous Background conversation in {location}."
            )

        if not handle.voice_history:
            return header

        recent_snippets: list[str] = []
        for item in handle.voice_history[-4:]:
            role = item.get("role")
            content = item.get("content")
            if role not in ("user", "assistant") or not isinstance(content, list):
                continue
            parts = [
                str(c.get("text", "")).strip()
                for c in content
                if isinstance(c, dict) and isinstance(c.get("text"), str) and c.get("text", "").strip()
            ]
            if parts:
                label = "User" if role == "user" else "Assistant"
                recent_snippets.append(f"{label}: {' '.join(parts)}")
        if not recent_snippets:
            return header
        summary = " | ".join(recent_snippets)
        if len(summary) > 360:
            summary = summary[-360:]
        return f"{header} Recent context: {summary}"

    async def _switch_hermes_session(
        self,
        call: _ActiveCall,
        handle: RoomSessionHandle,
        *,
        context_note: str | None = None,
    ) -> None:
        """Attach ``handle`` to ``call`` without interrupting the displaced Hermes thread."""
        if call.closed or self._active_call is not call:
            return

        prev_session_id = (
            call.session_handle.hermes_session_id if call.session_handle is not None else None
        )
        call.speech_generation += 1
        call.assistant_streaming_started = False
        if call.voice_conn is not None:
            call.voice_conn.clear_output_audio()
        await self._send_json(call.sink, {"type": "playback_flush"})

        # Stop listening to the previous thread's stream WITHOUT calling session.interrupt so
        # any in-flight Hermes work in the displaced thread completes safely in its own thread.
        if call.hermes_turn_task is not None and not call.hermes_turn_task.done():
            call.hermes_turn_task.cancel()
            try:
                await call.hermes_turn_task
            except asyncio.CancelledError:
                pass
            call.hermes_turn_task = None

        call.active_delegation_id = None
        call.active_execution_generation = None
        call.interrupted_next_prompt = False
        # Clear local voice_context transcript buffer so displaced-thread utterances never leak.
        call.accumulator.reset()

        call.session_handle = handle
        if handle.device_id:
            call.device_id = handle.device_id

        on_switched = getattr(self._policy, "on_session_switched", None)
        if callable(on_switched):
            result = on_switched(_CallControlAdapter(self, call), prev_session_id)
            if asyncio.iscoroutine(result):
                await result

        note = context_note or handle.extra_voice_context
        if note:
            self._send_voice_text(
                call,
                note,
                channel="commentary",
                delegation_id=None,
            )

        await self._broadcast_room_status()

    async def _maybe_handle_room_routing(
        self,
        call: _ActiveCall,
        settled: SettledDelegation,
    ) -> bool:
        """Pre-submit natural-language Handoff / Background return check (zero latency on single-room turns)."""
        has_candidates_fn = getattr(self._room_provider, "has_routing_candidates", None)
        if not callable(has_candidates_fn) or not has_candidates_fn(call.room_id):
            return False

        other_active_fn = getattr(self._room_provider, "other_active_room_ids", None)
        is_bg_active_fn = getattr(self._room_provider, "is_background_active", None)
        has_expired_bg_fn = getattr(self._room_provider, "has_expired_background", None)
        handoff_fn = getattr(self._room_provider, "handoff", None)
        return_bg_fn = getattr(self._room_provider, "return_to_background", None)

        other_active = list(other_active_fn(call.room_id)) if callable(other_active_fn) else []
        has_background = bool(is_bg_active_fn(call.room_id)) if callable(is_bg_active_fn) else False
        background_expired = (
            bool(has_expired_bg_fn(call.room_id)) if callable(has_expired_bg_fn) else False
        )

        decision = await classify_room_routing_intent(
            self._hermes,
            utterance=settled.prompt,
            current_room_id=call.room_id,
            other_active_rooms=other_active,
            has_background=has_background,
            background_expired=background_expired,
        )

        if call.closed or self._active_call is not call:
            return True

        if decision.action == "none":
            return False

        if decision.action == "handoff" and decision.source_room and callable(handoff_fn):
            new_handle = await handoff_fn(
                self._hermes,
                source_room_id=decision.source_room,
                dest_room_id=call.room_id,
                dest_device_id=call.device_id,
            )
            if call.closed or self._active_call is not call:
                return True

            if new_handle is None:
                call.accumulator.clear_active_delegation()
                self._send_voice_text(
                    call,
                    f"There isn't an active conversation in {decision.source_room} to continue right now.",
                    channel="speakable",
                    delegation_id=settled.delegation_id,
                )
                await self._broadcast_room_status()
                return True

            commentary = self._format_session_switch_commentary(
                new_handle,
                action="handoff",
                source_room=decision.source_room,
            )
            await self._switch_hermes_session(call, new_handle, context_note=commentary)

            if decision.follow_up_prompt:
                follow_up_context = call.accumulator.build_voice_context(
                    room_header=self._build_room_header(call)
                )
                follow_up_settled = SettledDelegation(
                    delegation_id=settled.delegation_id,
                    utterance_id=settled.utterance_id,
                    prompt=decision.follow_up_prompt,
                    voice_context=follow_up_context,
                    fragments=settled.fragments,
                    held_s=settled.held_s,
                )
                await self._start_delegation(call, follow_up_settled)
            else:
                self._send_voice_text(
                    call,
                    f"Okay, I've moved the {decision.source_room} conversation here to {call.room_id}.",
                    channel="speakable",
                    delegation_id=settled.delegation_id,
                )
            return True

        if decision.action == "return_background" and callable(return_bg_fn):
            restored_handle, status = await return_bg_fn(
                self._hermes,
                room_id=call.room_id,
                device_id=call.device_id,
            )
            if call.closed or self._active_call is not call:
                return True

            if status == "restored" and restored_handle is not None:
                commentary = self._format_session_switch_commentary(
                    restored_handle,
                    action="return_background",
                )
                await self._switch_hermes_session(call, restored_handle, context_note=commentary)

                if decision.follow_up_prompt:
                    follow_up_context = call.accumulator.build_voice_context(
                        room_header=self._build_room_header(call)
                    )
                    follow_up_settled = SettledDelegation(
                        delegation_id=settled.delegation_id,
                        utterance_id=settled.utterance_id,
                        prompt=decision.follow_up_prompt,
                        voice_context=follow_up_context,
                        fragments=settled.fragments,
                        held_s=settled.held_s,
                    )
                    await self._start_delegation(call, follow_up_settled)
                else:
                    self._send_voice_text(
                        call,
                        f"Okay, we're back on your previous {call.room_id} conversation.",
                        channel="speakable",
                        delegation_id=settled.delegation_id,
                    )
                return True

            call.accumulator.clear_active_delegation()
            notice = (
                "Your previous conversation in this room has expired and is no longer available "
                "to return to, so we'll stay on the current conversation."
                if status == "expired"
                else "There isn't a previous background conversation in this room to return to."
            )
            self._send_voice_text(
                call,
                notice,
                channel="speakable",
                delegation_id=settled.delegation_id,
            )
            await self._broadcast_room_status()
            return True

        return False

    async def _start_delegation(self, call: _ActiveCall, settled: SettledDelegation) -> None:
        if call.session_handle is None or call.closed or self._active_call is not call:
            return

        speaker_match: SpeakerMatchResult | None = None
        if self._speaker_matcher.is_active:
            chunks = call.speaker_audio_buffer.drain()
            pcm_24k = b"".join(chunks)
            if pcm_24k:
                resampler = PcmStreamResampler(AUDIO_SAMPLE_RATE, 16000)
                pcm_16k = resampler.resample(pcm_24k)
                try:
                    speaker_match = await self._speaker_matcher.identify(
                        pcm_16k, sample_rate=16000
                    )
                except Exception as exc:
                    logger.warning("Local speaker recognition failed: %s", exc)
                    speaker_match = None
            else:
                speaker_match = await self._speaker_matcher.identify(b"", sample_rate=16000)

            if call.closed or self._active_call is not call:
                return

            call.last_speaker_match = speaker_match
            if speaker_match is not None:
                await self._device_registry.notify_event(
                    "speaker_identified",
                    {
                        "room_id": call.room_id,
                        "device_id": call.device_id,
                        "match": speaker_match.to_public_dict(),
                    },
                )
                if speaker_match.guest_access:
                    # Guest access isolation: do NOT delegate to Hermes, do NOT access household
                    # memory or tools. Reply locally via GPT-Live.
                    call.accumulator.clear_active_delegation()
                    self._send_voice_text(
                        call,
                        "Guest mode is active for an unrecognized voice, so I can't access "
                        "household tools or personal memory right now. Please ask a household "
                        "member to speak if you need Hermes.",
                        channel="speakable",
                        delegation_id=settled.delegation_id,
                    )
                    return

                note = speaker_match.to_voice_context_note()
                if note:
                    if speaker_match.matched and speaker_match.hermes_profile:
                        note = (
                            f"{note} Preferred member profile: {speaker_match.hermes_profile}."
                        )
                    merged_context = (
                        f"{note}\n{settled.voice_context}" if settled.voice_context else note
                    )
                    settled = SettledDelegation(
                        delegation_id=settled.delegation_id,
                        utterance_id=settled.utterance_id,
                        prompt=settled.prompt,
                        voice_context=merged_context[: self._config.voice_context_max_chars],
                        fragments=settled.fragments,
                        held_s=settled.held_s,
                    )

        # Cancel any prior turn stream cleanly before starting the new turn.
        if call.hermes_turn_task is not None and not call.hermes_turn_task.done():
            call.hermes_turn_task.cancel()
            try:
                await call.hermes_turn_task
            except asyncio.CancelledError:
                pass
            call.hermes_turn_task = None

        call.active_turn_seq += 1
        turn_seq = call.active_turn_seq
        turn_speech_gen = call.speech_generation
        call.active_delegation_id = settled.delegation_id
        call.accumulator.set_active_delegation(settled.delegation_id)
        call.assistant_streaming_started = False

        was_interrupted = call.interrupted_next_prompt
        call.interrupted_next_prompt = False

        session_id = call.session_handle.hermes_session_id
        await self._room_provider.on_activity(
            call.room_id, session_id, device_id=call.device_id
        )
        await self._policy.on_delegation_started(_CallControlAdapter(self, call), settled)

        submitted_event = asyncio.Event()
        call.hermes_turn_task = asyncio.create_task(
            self._run_hermes_delegation(
                call,
                session_id=session_id,
                expected_call_id=call.call_id,
                settled=settled,
                turn_seq=turn_seq,
                turn_speech_gen=turn_speech_gen,
                interrupted=was_interrupted,
                submitted_event=submitted_event,
                speaker_match=speaker_match,
            ),
            name=f"hermes-turn-{call.room_id}-{turn_seq}",
        )
        await submitted_event.wait()
        if (
            not call.closed
            and self._active_call is call
            and call.active_turn_seq == turn_seq
            and (
                call.active_delegation_id == settled.delegation_id
                or call.assistant_streaming_started
            )
            and call.state != "speaking"
        ):
            await self._set_state(call, "thinking")

    async def _run_hermes_delegation(
        self,
        call: _ActiveCall,
        *,
        session_id: str,
        expected_call_id: int,
        settled: SettledDelegation,
        turn_seq: int,
        turn_speech_gen: int,
        interrupted: bool,
        submitted_event: asyncio.Event,
        speaker_match: SpeakerMatchResult | None = None,
    ) -> None:
        ctrl = _CallControlAdapter(self, call)
        accumulated_deltas = ""
        pending_sentence_buf = ""
        final_reply = ""

        try:
            async with self._hermes.subscribe_events(session_id=session_id) as event_queue:
                prompt_meta: dict[str, Any] = {
                    "room_id": call.room_id,
                    "device_id": call.device_id,
                }
                if speaker_match is not None and speaker_match.matched:
                    prompt_meta["speaker_member_id"] = speaker_match.member_id
                    prompt_meta["speaker_display_name"] = speaker_match.display_name
                    if speaker_match.hermes_profile:
                        prompt_meta["speaker_hermes_profile"] = speaker_match.hermes_profile
                submit_resp = await self._hermes.prompt_submit(
                    session_id,
                    settled.prompt or "Please respond.",
                    surface="voice-live",
                    voice_context=settled.voice_context,
                    interrupted=interrupted,
                    metadata=prompt_meta,
                )
                if not self._matches_call_session(
                    call, session_id, expected_call_id=expected_call_id
                ):
                    return
                self._maybe_record_stored_session_id(
                    call, session_id, submit_resp.get("stored_session_id")
                )
                exec_gen = submit_resp.get("execution_generation")
                if isinstance(exec_gen, int):
                    call.active_execution_generation = exec_gen
                submitted_event.set()

                while not call.closed:
                    if (
                        call.speech_generation != turn_speech_gen
                        or call.active_turn_seq != turn_seq
                        or not self._matches_call_session(
                            call, session_id, expected_call_id=expected_call_id
                        )
                    ):
                        return

                    ev = await event_queue.get()

                    if (
                        call.speech_generation != turn_speech_gen
                        or call.active_turn_seq != turn_seq
                        or not self._matches_call_session(
                            call, session_id, expected_call_id=expected_call_id
                        )
                    ):
                        return

                    if ev.method == "gateway.disconnected":
                        raise HermesRpcError("Hermes gateway WebSocket disconnected")

                    # Strict per-event session isolation: never process or speak events belonging
                    # to a disconnected room or displaced/handed-off Hermes thread.
                    if not self._matches_call_session(
                        call, ev.session_id, expected_call_id=expected_call_id
                    ):
                        continue

                    if ev.method == "session.info":
                        self._maybe_record_stored_session_id(
                            call, session_id, ev.params.get("stored_session_id")
                        )
                        info_gen = ev.params.get("execution_generation")
                        if isinstance(info_gen, int) and (
                            call.active_execution_generation is None
                            or info_gen >= call.active_execution_generation
                        ):
                            call.active_execution_generation = info_gen

                    ev_exec_gen = ev.params.get("execution_generation")
                    if (
                        isinstance(ev_exec_gen, int)
                        and call.active_execution_generation is not None
                        and ev_exec_gen != call.active_execution_generation
                    ):
                        continue

                    await self._policy.on_hermes_event(ctrl, ev)

                    if ev.method == "message.delta":
                        delta = ev.params.get("delta") or ev.params.get("text") or ""
                        if isinstance(delta, str) and delta:
                            accumulated_deltas += delta
                            pending_sentence_buf += delta
                            sentences, pending_sentence_buf = _extract_complete_sentences(
                                pending_sentence_buf
                            )
                            for sentence in sentences:
                                if not self._send_voice_text(
                                    call,
                                    sentence,
                                    channel="speakable",
                                    delegation_id=settled.delegation_id,
                                    generation=turn_speech_gen,
                                ):
                                    return
                                call.assistant_streaming_started = True
                    elif ev.method == "message.complete":
                        complete_text = ev.params.get("text")
                        if isinstance(complete_text, str) and complete_text:
                            if not accumulated_deltas:
                                pending_sentence_buf = complete_text
                            elif complete_text.startswith(accumulated_deltas):
                                pending_sentence_buf += complete_text[len(accumulated_deltas) :]
                            final_reply = complete_text.strip()
                        else:
                            final_reply = accumulated_deltas.strip()

                        remainder = pending_sentence_buf.strip()
                        if remainder:
                            if not self._send_voice_text(
                                call,
                                remainder,
                                channel="speakable",
                                delegation_id=settled.delegation_id,
                                generation=turn_speech_gen,
                            ):
                                return
                            call.assistant_streaming_started = True
                        break
                    elif ev.method in ("error", "turn.error", "prompt.error", "session.error"):
                        err_msg = str(
                            ev.params.get("message") or ev.params.get("error") or "Hermes turn failed"
                        )
                        raise HermesRpcError(err_msg)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            safe_exc = sanitize_sensitive_text(str(exc), self._config.hermes_session_token)
            logger.warning("Hermes delegation failed for room %s: %s", call.room_id, safe_exc)
            if not call.closed and call.speech_generation == turn_speech_gen:
                code = _classify_alert(exc)
                await self._send_json(
                    call.sink,
                    {"type": "alert", "code": code, "message": _safe_alert_message(code)},
                )
                if call.state == "thinking":
                    await self._set_state(call, "listening")
        finally:
            submitted_event.set()
            if call.active_turn_seq == turn_seq:
                call.active_delegation_id = None
                call.active_execution_generation = None
                call.accumulator.clear_active_delegation()
                if not call.closed and call.speech_generation == turn_speech_gen:
                    await self._policy.on_delegation_completed(
                        ctrl, settled.delegation_id, final_reply
                    )
                    # If Hermes completed without producing any spoken reply (or errored out),
                    # never leave the speaker stuck in "thinking" with no silence timer.
                    if call.state == "thinking" and not call.assistant_streaming_started:
                        await self._set_state(call, "listening")
                        await self._policy.on_playback_done(ctrl)

    def _maybe_record_stored_session_id(
        self,
        call: _ActiveCall,
        runtime_session_id: str,
        raw_stored_id: Any,
    ) -> None:
        if not isinstance(raw_stored_id, str) or not raw_stored_id.strip():
            return
        cleaned = raw_stored_id.strip()
        handle = call.session_handle
        if handle is not None and handle.stored_session_id != cleaned:
            call.session_handle = replace(handle, stored_session_id=cleaned)
        updater = getattr(self._room_provider, "update_stored_session_id", None)
        if callable(updater):
            updater(call.room_id, runtime_session_id, cleaned)

    async def _steer_active_delegation(self, call: _ActiveCall, aside: SettledAside) -> None:
        if call.session_handle is None or call.closed:
            return
        if not aside.text.strip():
            return
        session_id = call.session_handle.hermes_session_id
        await self._room_provider.on_activity(
            call.room_id, session_id, device_id=call.device_id
        )
        try:
            await self._hermes.session_steer(
                session_id,
                aside.text,
                execution_generation=call.active_execution_generation,
            )
        except HermesRpcError as exc:
            safe_exc = sanitize_sensitive_text(str(exc), self._config.hermes_session_token)
            logger.warning("session.steer failed for room %s: %s", call.room_id, safe_exc)

    async def redirect_active_delegation(self, room_id: str, text: str) -> None:
        """Redirect an active Hermes turn (generation-fenced) and flush stale speech."""
        call = self._active_call
        if call is None or call.closed or call.room_id != room_id or call.session_handle is None:
            return
        if not text.strip():
            return

        call.speech_generation += 1
        if call.voice_conn is not None:
            call.voice_conn.clear_output_audio()
        await self._send_json(call.sink, {"type": "playback_flush"})

        await self._hermes.session_redirect(
            call.session_handle.hermes_session_id,
            text.strip(),
            execution_generation=call.active_execution_generation,
        )

    async def _perform_barge_in(self, call: _ActiveCall, *, source: str) -> None:
        """Immediately flush room playback, drop stale speech generations, and interrupt Hermes."""
        is_progress_update_barge_in = (
            source == "input_transcript"
            and call.active_delegation_id is not None
            and not call.assistant_streaming_started
        )
        call.assistant_streaming_started = False

        if call.voice_conn is not None:
            call.voice_conn.clear_output_audio()

        await self._send_json(call.sink, {"type": "playback_flush"})

        has_pending_req = getattr(self._policy, "has_pending_server_request", None)
        pending_req_active = False
        if callable(has_pending_req):
            try:
                pending_req_active = bool(has_pending_req(call.call_id))
            except TypeError:
                pending_req_active = bool(has_pending_req())
        if pending_req_active:
            if call.state in ("speaking", "thinking"):
                await self._set_state(call, "listening")
            await self._policy.on_barge_in(_CallControlAdapter(self, call), source=source)
            return

        if is_progress_update_barge_in:
            # User spoke over a Voice progress update while Hermes is still running a slow
            # Delegation (answer streaming has not started). Flush local playback and switch
            # to listening WITHOUT calling session.interrupt so the slow work continues and
            # can be steered via aside.
            if call.state in ("speaking", "thinking"):
                await self._set_state(call, "listening")
            await self._policy.on_barge_in(_CallControlAdapter(self, call), source=source)
            return

        call.speech_generation += 1

        # Capture active delegation state BEFORE cancelling hermes_turn_task (whose finally clears it).
        had_active_delegation = (
            call.active_delegation_id is not None
            or call.active_execution_generation is not None
        )
        exec_gen = call.active_execution_generation

        # Cancel streaming task so late deltas from the superseded turn cannot emit speech.
        if call.hermes_turn_task is not None and not call.hermes_turn_task.done():
            call.hermes_turn_task.cancel()
            try:
                await call.hermes_turn_task
            except asyncio.CancelledError:
                pass
            call.hermes_turn_task = None

        call.active_delegation_id = None
        call.active_execution_generation = None
        call.accumulator.clear_active_delegation()

        if had_active_delegation and call.session_handle is not None:
            call.interrupted_next_prompt = True
            try:
                await self._hermes.session_interrupt(
                    call.session_handle.hermes_session_id,
                    execution_generation=exec_gen,
                )
            except HermesRpcError as exc:
                logger.warning("session.interrupt failed on barge-in: %s", exc)

        if call.state in ("speaking", "thinking"):
            await self._set_state(call, "listening")

        await self._policy.on_barge_in(_CallControlAdapter(self, call), source=source)

    def _send_voice_text(
        self,
        call: _ActiveCall,
        text: str,
        *,
        channel: Literal["speakable", "commentary"],
        delegation_id: str | None = None,
        generation: int | None = None,
    ) -> bool:
        if (
            call.closed
            or self._active_call is not call
            or call.voice_conn is None
            or not call.voice_conn.is_connected
        ):
            return False
        if generation is not None and generation != call.speech_generation:
            return False
        cleaned = text.strip()
        if not cleaned:
            return False
        try:
            if channel == "speakable":
                call.voice_conn.send_speakable(cleaned, delegation_id=delegation_id)
            else:
                call.voice_conn.send_commentary(cleaned, delegation_id=delegation_id)
        except VoiceConnectionError:
            return False
        return True

    async def _set_state(self, call: _ActiveCall, new_state: RoomCallState) -> None:
        if call.closed and new_state != "idle":
            return
        if call.state == new_state:
            return
        call.state = new_state
        if call.device_id:
            await self._device_registry.update_device_state(
                call.device_id,
                new_state,
            )
        await self._send_json(
            call.sink,
            {
                "type": "state",
                "state": new_state,
                "room_id": call.room_id,
                "active_room_id": self.active_room_id,
            },
        )

    async def _send_json(self, sink: RoomTransportSink, payload: dict[str, Any]) -> None:
        if sink.is_closed:
            return
        try:
            await sink.send_json(payload)
        except Exception:
            pass

    async def _teardown_call(self, call: _ActiveCall, *, reason: str) -> None:
        if call.closed:
            return
        call.closed = True
        call.speech_generation += 1
        delegation_active = call.active_delegation_id is not None

        if self._active_call is call:
            self._active_call = None

        # Immediately discard any buffered pre-connect and speaker recognition audio.
        call.pre_connect_buffer.clear()
        call.speaker_audio_buffer.clear()

        current_task = asyncio.current_task()
        tasks_to_cancel = [
            task
            for task in (
                call.connect_task,
                call.voice_event_task,
                call.audio_downlink_task,
                call.hermes_turn_task,
            )
            if task is not None and task is not current_task and not task.done()
        ]
        for task in tasks_to_cancel:
            task.cancel()
        if tasks_to_cancel:
            await asyncio.gather(*tasks_to_cancel, return_exceptions=True)

        voice_conn = call.voice_conn
        call.voice_conn = None
        if voice_conn is not None:
            voice_conn.clear_input_audio()
            voice_conn.clear_output_audio()
            await voice_conn.close()

        call.accumulator.reset_pending()

        try:
            await self._policy.on_connection_closed(_CallControlAdapter(self, call), reason)
        except Exception:
            logger.exception("Error in policy.on_connection_closed")

        if call.session_handle is not None:
            try:
                await self._room_provider.on_live_connection_ended(
                    call.room_id,
                    call.session_handle.hermes_session_id,
                    reason=reason,
                    delegation_active=delegation_active,
                )
            except Exception:
                logger.exception("Error in room_provider.on_live_connection_ended")

        call.state = "idle"
        is_superseded = (
            self._active_call is not None
            and self._active_call is not call
            and (
                self._active_call.sink is call.sink
                or (call.device_id is not None and self._active_call.device_id == call.device_id)
            )
        )
        if not is_superseded:
            if call.device_id:
                self._device_registry.mark_cloud_audio_stopped(call.device_id)
                rec = self._device_registry.get_device(call.device_id)
                if rec is not None and rec.connected:
                    await self._device_registry.update_device_state(
                        call.device_id,
                        "idle",
                        capture_mode="idle",
                        bridge_sending_to_cloud=False,
                    )
            await self._send_json(call.sink, {"type": "session_ended", "reason": reason})
            await self._send_json(
                call.sink,
                {
                    "type": "state",
                    "state": "idle",
                    "room_id": call.room_id,
                    "active_room_id": self.active_room_id,
                },
            )
        await self._broadcast_room_status()
