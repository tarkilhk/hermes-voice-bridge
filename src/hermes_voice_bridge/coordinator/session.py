"""Pre-connect PCM16 audio buffer, collaborator seams, and VoiceCoordinator."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from hermes_voice_bridge.config import BridgeConfig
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
)
from hermes_voice_bridge.hermes.client import HermesClient
from hermes_voice_bridge.hermes.models import HermesEvent, HermesServerRequest
from hermes_voice_bridge.voice.audio import (
    AUDIO_CHANNELS,
    AUDIO_SAMPLE_RATE,
    AUDIO_SAMPLE_WIDTH,
)
from hermes_voice_bridge.voice.engine import (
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
    def room_id(self) -> str: ...

    @property
    def device_id(self) -> str | None: ...

    @property
    def hermes_session_id(self) -> str | None: ...

    @property
    def active_delegation_id(self) -> str | None: ...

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


@dataclass
class _ActiveCall:
    room_id: str
    device_id: str | None
    sink: RoomTransportSink
    pre_connect_buffer: PreConnectAudioBuffer
    accumulator: UtteranceAccumulator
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
    def room_id(self) -> str:
        return self._call.room_id

    @property
    def device_id(self) -> str | None:
        return self._call.device_id

    @property
    def hermes_session_id(self) -> str | None:
        return self._call.session_handle.hermes_session_id if self._call.session_handle else None

    @property
    def active_delegation_id(self) -> str | None:
        return self._call.active_delegation_id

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
        self._call.session_handle = handle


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
        delegation_settle_s: float = DEFAULT_DELEGATION_SETTLE_S,
        delegation_hold_max_s: float = DEFAULT_DELEGATION_HOLD_MAX_S,
        aside_settle_s: float | None = None,
        preconnect_max_duration_s: float = DEFAULT_PRECONNECT_MAX_DURATION_S,
    ) -> None:
        self._config = config
        self._hermes = hermes
        self._voice_engine = voice_engine
        self._room_provider: RoomSessionProvider = room_provider or DefaultRoomSessionProvider()
        self._policy: ResiliencePolicy = resilience_policy or NullResiliencePolicy()

        self._delegation_settle_s = delegation_settle_s
        self._delegation_hold_max_s = delegation_hold_max_s
        self._aside_settle_s = aside_settle_s
        self._preconnect_max_duration_s = preconnect_max_duration_s

        self._rooms: dict[str, tuple[RoomTransportSink, str | None]] = {}
        self._active_call: _ActiveCall | None = None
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

    def _install_server_request_hooks(self) -> None:
        if self._server_request_hooks_installed:
            return
        self._server_request_hooks_installed = True

        async def _handle_request(req: HermesServerRequest) -> dict[str, Any] | None:
            call = self._active_call
            if call is None or call.closed:
                return None
            if (
                req.session_id is not None
                and call.session_handle is not None
                and req.session_id != call.session_handle.hermes_session_id
            ):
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
    ) -> None:
        """Attach a connected room client transport sink."""
        self._rooms[room_id] = (sink, device_id)
        current_state: RoomCallState = (
            self._active_call.state
            if self._active_call is not None and self._active_call.room_id == room_id
            else "idle"
        )
        await self._send_json(sink, {"type": "state", "state": current_state, "room_id": room_id})

    async def detach_room(self, room_id: str, sink: RoomTransportSink | None = None) -> None:
        """Detach a room client transport sink and close its live voice connection if active."""
        existing = self._rooms.get(room_id)
        if existing is not None and (sink is None or existing[0] is sink):
            del self._rooms[room_id]

        if self._active_call is not None and self._active_call.room_id == room_id:
            if sink is None or self._active_call.sink is sink:
                await self._teardown_call(self._active_call, reason="client_disconnected")

    async def wake(self, room_id: str, *, device_id: str | None = None) -> None:
        """Initiate a Live voice connection for ``room_id`` and start pre-connect audio buffering.

        Returns immediately once the room enters ``connecting`` state so the transport loop
        can feed early PCM16 frames into ``PreConnectAudioBuffer`` while WebRTC negotiates.
        """
        room_entry = self._rooms.get(room_id)
        if room_entry is None:
            raise VoiceConnectionError(f"Room {room_id!r} is not attached")
        sink, attached_device_id = room_entry
        effective_device_id = device_id or attached_device_id or f"{room_id}-device"

        if self._active_call is not None:
            if self._active_call.room_id == room_id and not self._active_call.closed:
                # Already connecting or live in this room.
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
        call = _ActiveCall(
            room_id=room_id,
            device_id=effective_device_id,
            sink=sink,
            pre_connect_buffer=pre_connect_buffer,
            accumulator=accumulator,
            state="connecting",
        )
        self._active_call = call
        await self._send_json(sink, {"type": "state", "state": "connecting", "room_id": room_id})

        call.connect_task = asyncio.create_task(
            self._connect_call(call),
            name=f"voice-connect-{room_id}",
        )

    def push_room_audio(self, room_id: str, pcm_bytes: bytes) -> int:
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

        if call.voice_conn is None:
            return call.pre_connect_buffer.push(pcm_bytes)

        return call.voice_conn.send_audio(pcm_bytes)

    async def handle_barge_in(self, room_id: str, *, source: str = "client_frame") -> None:
        """Handle an explicit barge-in signal from the room client."""
        call = self._active_call
        if call is None or call.closed or call.room_id != room_id:
            return
        await self._perform_barge_in(call, source=source)

    async def handle_playback_done(self, room_id: str) -> None:
        """Handle ``playback_done`` from the room client after audio playback finishes."""
        call = self._active_call
        if call is None or call.closed or call.room_id != room_id:
            return

        call.assistant_streaming_started = False
        if call.state == "speaking":
            next_state: RoomCallState = (
                "listening" if call.active_delegation_id is None else "thinking"
            )
            await self._set_state(call, next_state)

        await self._policy.on_playback_done(_CallControlAdapter(self, call))

    async def hangup(self, room_id: str, *, reason: str = "client_hangup") -> None:
        """Close the active Live voice connection for ``room_id`` without cancelling Hermes work."""
        call = self._active_call
        if call is None or call.room_id != room_id:
            return
        await self._teardown_call(call, reason=reason)

    async def close(self) -> None:
        """Close any active Live voice connection and clean up hooks."""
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
            )
            voice_conn = await self._voice_engine.connect(voice_context)

            if call.closed or self._active_call is not call:
                call.pre_connect_buffer.clear()
                await voice_conn.close()
                return

            # Atomically flush buffered pre-connect PCM16 in exact FIFO order BEFORE
            # exposing call.voice_conn so live audio never jumps ahead of buffered speech.
            buffered_chunks = call.pre_connect_buffer.drain()
            for chunk in buffered_chunks:
                voice_conn.send_audio(chunk)
            call.voice_conn = voice_conn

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
            logger.warning("Failed to open live voice connection for room %s: %s", call.room_id, exc)
            call.pre_connect_buffer.clear()
            if voice_conn is not None:
                await voice_conn.close()
            code = _classify_alert(exc)
            if not call.closed:
                await self._send_json(
                    call.sink,
                    {"type": "alert", "code": code, "message": str(exc)},
                )
                await self._teardown_call(call, reason=code)

    async def _run_downlink_audio_loop(self, call: _ActiveCall) -> None:
        voice_conn = call.voice_conn
        if voice_conn is None:
            return
        try:
            while not call.closed and voice_conn.is_connected:
                pcm = await voice_conn.next_output_audio()
                if not pcm or call.closed:
                    continue
                if call.sink.is_closed:
                    break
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
                logger.warning("Voice event loop error for room %s: %s", call.room_id, exc)
                await self._send_json(
                    call.sink,
                    {"type": "alert", "code": _classify_alert(exc), "message": str(exc)},
                )
                await self._teardown_call(call, reason="voice_error")

    async def _handle_voice_event(self, call: _ActiveCall, event: Any) -> None:
        if isinstance(event, SessionStartedEvent):
            return

        if isinstance(event, InputTranscriptEvent):
            if event.text.strip():
                # Barge-in when user speaks while assistant is speaking or queued to speak.
                if call.state == "speaking" or call.assistant_streaming_started:
                    await self._perform_barge_in(call, source="input_transcript")

                call.accumulator.add_input_fragment(event)
                await self._send_json(
                    call.sink,
                    {"type": "transcript", "speaker": "user", "text": event.text},
                )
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
            code = _classify_alert(VoiceConnectionError(f"{event.code or ''}: {event.message}"))
            await self._send_json(
                call.sink,
                {"type": "alert", "code": code, "message": event.message},
            )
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

    async def _start_delegation(self, call: _ActiveCall, settled: SettledDelegation) -> None:
        if call.session_handle is None or call.closed:
            return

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
                settled=settled,
                turn_seq=turn_seq,
                turn_speech_gen=turn_speech_gen,
                interrupted=was_interrupted,
                submitted_event=submitted_event,
            ),
            name=f"hermes-turn-{call.room_id}-{turn_seq}",
        )
        await submitted_event.wait()
        if not call.closed and call.active_turn_seq == turn_seq and call.state != "speaking":
            await self._set_state(call, "thinking")

    async def _run_hermes_delegation(
        self,
        call: _ActiveCall,
        *,
        session_id: str,
        settled: SettledDelegation,
        turn_seq: int,
        turn_speech_gen: int,
        interrupted: bool,
        submitted_event: asyncio.Event,
    ) -> None:
        ctrl = _CallControlAdapter(self, call)
        accumulated_deltas = ""
        pending_sentence_buf = ""
        final_reply = ""

        try:
            async with self._hermes.subscribe_events(session_id=session_id) as event_queue:
                submit_resp = await self._hermes.prompt_submit(
                    session_id,
                    settled.prompt or "Please respond.",
                    surface="voice-live",
                    voice_context=settled.voice_context,
                    interrupted=interrupted,
                    metadata={"room_id": call.room_id, "device_id": call.device_id},
                )
                exec_gen = submit_resp.get("execution_generation")
                if isinstance(exec_gen, int):
                    call.active_execution_generation = exec_gen
                submitted_event.set()

                while not call.closed:
                    if call.speech_generation != turn_speech_gen or call.active_turn_seq != turn_seq:
                        return

                    ev = await event_queue.get()

                    if call.speech_generation != turn_speech_gen or call.active_turn_seq != turn_seq:
                        return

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
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("Hermes delegation failed for room %s: %s", call.room_id, exc)
            if not call.closed and call.speech_generation == turn_speech_gen:
                await self._send_json(
                    call.sink,
                    {"type": "alert", "code": _classify_alert(exc), "message": str(exc)},
                )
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
            logger.warning("session.steer failed for room %s: %s", call.room_id, exc)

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
        call.assistant_streaming_started = False

        if call.voice_conn is not None:
            call.voice_conn.clear_output_audio()

        await self._send_json(call.sink, {"type": "playback_flush"})

        has_pending_req = getattr(self._policy, "has_pending_server_request", None)
        if callable(has_pending_req) and has_pending_req():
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
        if call.closed or call.voice_conn is None or not call.voice_conn.is_connected:
            return False
        if generation is not None and generation != call.speech_generation:
            return False
        cleaned = text.strip()
        if not cleaned:
            return False
        if channel == "speakable":
            call.voice_conn.send_speakable(cleaned, delegation_id=delegation_id)
        else:
            call.voice_conn.send_commentary(cleaned, delegation_id=delegation_id)
        return True

    async def _set_state(self, call: _ActiveCall, new_state: RoomCallState) -> None:
        if call.closed and new_state != "idle":
            return
        if call.state == new_state:
            return
        call.state = new_state
        await self._send_json(
            call.sink,
            {"type": "state", "state": new_state, "room_id": call.room_id},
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

        # Immediately discard any buffered pre-connect audio.
        call.pre_connect_buffer.clear()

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
        await self._send_json(call.sink, {"type": "session_ended", "reason": reason})
        await self._send_json(
            call.sink,
            {"type": "state", "state": "idle", "room_id": call.room_id},
        )
