"""VoiceEngine abstraction and headless ChatGPT-subscription GptLiveEngine."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from aiortc import (
    MediaStreamTrack,
    RTCConfiguration,
    RTCDataChannel,
    RTCPeerConnection,
    RTCSessionDescription,
)
from aiortc.mediastreams import MediaStreamError

from hermes_voice_bridge.config import BridgeConfig
from hermes_voice_bridge.errors import (
    ProtocolViolationError,
    SubscriptionAuthError,
    VoiceConnectionError,
)
from hermes_voice_bridge.hermes.client import HermesClient
from hermes_voice_bridge.hermes.models import VoiceLiveStatus
from hermes_voice_bridge.voice.audio import PcmOutputResampler, QueuedPcmAudioTrack
from hermes_voice_bridge.voice.frameless_bidi import (
    LiveWireProtocol,
    SessionClosedEvent,
    VoiceWireEvent,
    WireErrorEvent,
    decode_wire_event,
    encode_commentary_append,
    encode_input_audio_pause,
    encode_input_audio_resume,
    encode_session_close,
    encode_speakable_append,
    parse_wire_protocol,
    serialize_wire_event,
)

OAI_EVENTS_CHANNEL_LABEL = "oai-events"

DEFAULT_DEVELOPER_PERSONA = (
    "You are Alfred, the household's spoken butler and the voice of Hermes. "
    "Speak in concise, natural spoken sentences with the warm, grounded, understated British "
    "cadence and dry wit of Michael Caine's Alfred Pennyworth — unhurried, loyal, gently "
    "teasing when earned, and clear over a room speaker.\n\n"
    "- Answer directly for casual conversation, general knowledge, math, explanations, and "
    "quick clarifications.\n"
    "- Delegate to Hermes for anything involving the household — pantry inventory, groceries, "
    "coffee, the wine fridge, recipes, smart home devices, household members, personal memory, "
    "schedules — plus live information (weather, news, web search), actions or tools, or "
    "continuing another room's conversation or returning to a previous conversation.\n"
    "- On a goodbye or request to hang up or stop listening, offer a brief warm sign-off and "
    "stop; the room speaker disconnects automatically."
)

WireEventCallback = Callable[[VoiceWireEvent], Awaitable[None] | None]
AudioFrameCallback = Callable[[bytes], Awaitable[None] | None]


@dataclass(frozen=True, slots=True)
class VoiceSessionContext:
    """Room, device, and initial history context passed when opening a live voice connection."""

    room_name: str | None = None
    device_id: str | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    developer_persona: str | None = None


def build_initial_history(
    context: VoiceSessionContext | None,
    *,
    inject_developer_persona: bool,
    default_persona: str | None = None,
) -> list[dict[str, Any]]:
    """Build the ``history`` list for ``POST /api/audio/voice-live/session``.

    When ``inject_developer_persona`` is True, prepends a ``developer`` message item
    (mitigating Hermes PR #172944 where ``gpt-live-1.1-codex`` ignores ``session.instructions``)
    carrying the Hermes Voice persona and room/device identity when present.
    """
    items: list[dict[str, Any]] = []
    if inject_developer_persona:
        base_persona = (
            context.developer_persona
            if context is not None and context.developer_persona
            else (default_persona or DEFAULT_DEVELOPER_PERSONA)
        )
        location_parts: list[str] = []
        if context is not None and context.room_name:
            location_parts.append(f"Room: {context.room_name}.")
        if context is not None and context.device_id:
            location_parts.append(f"Device: {context.device_id}.")
        persona_text = (
            f"{base_persona} {' '.join(location_parts)}" if location_parts else base_persona
        )
        items.append(
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": persona_text}],
            }
        )

    if context is not None and context.history:
        items.extend(dict(item) for item in context.history)
    return items


class LiveVoiceConnection(ABC):
    """Abstract handle for an active two-way live voice connection."""

    @property
    @abstractmethod
    def session_id(self) -> str: ...

    @property
    @abstractmethod
    def protocol(self) -> str: ...

    @property
    @abstractmethod
    def engine_name(self) -> str: ...

    @property
    @abstractmethod
    def is_connected(self) -> bool: ...

    @abstractmethod
    def push_input_audio(self, pcm_bytes: bytes, *, pad_tail: bool = False) -> int: ...

    def send_audio(self, pcm_bytes: bytes, *, pad_tail: bool = False) -> int:
        """Alias for ``push_input_audio`` for transport/coordinator ergonomics."""
        return self.push_input_audio(pcm_bytes, pad_tail=pad_tail)

    @abstractmethod
    def clear_input_audio(self) -> None: ...

    def clear_output_audio(self) -> None:
        """Immediately discard any buffered downlink audio waiting to be delivered."""
        return None

    @abstractmethod
    def send_speakable(
        self,
        text: str,
        delegation_id: str | None = None,
    ) -> list[dict[str, Any]]: ...

    @abstractmethod
    def send_commentary(
        self,
        text: str,
        delegation_id: str | None = None,
    ) -> list[dict[str, Any]]: ...

    @abstractmethod
    def pause_input_audio(self) -> None: ...

    @abstractmethod
    def resume_input_audio(self) -> None: ...

    @abstractmethod
    async def next_event(self, *, timeout_s: float | None = None) -> VoiceWireEvent: ...

    @abstractmethod
    async def next_output_audio(self, *, timeout_s: float | None = None) -> bytes: ...

    @abstractmethod
    async def close(self) -> None: ...


class VoiceEngine(ABC):
    """Abstract interface decoupling room coordination & audio from the voice backend."""

    name: str

    @abstractmethod
    async def check_preflight(self) -> VoiceLiveStatus:
        """Verify voice engine readiness and fail closed if policy constraints are unmet."""

    @abstractmethod
    async def connect(
        self,
        context: VoiceSessionContext | None = None,
    ) -> LiveVoiceConnection:
        """Open a live voice connection."""


def _put_bounded_drop_oldest(queue: asyncio.Queue[bytes], item: bytes) -> None:
    if queue.full():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
    queue.put_nowait(item)


def _drain_queue(queue: asyncio.Queue[Any]) -> None:
    while True:
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            break


class GptLiveConnection(LiveVoiceConnection):
    """Active headless WebRTC + ``oai-events`` connection (``frameless_bidi`` or ``live``)."""

    def __init__(
        self,
        *,
        session_id: str,
        protocol: LiveWireProtocol,
        engine_name: str,
        pc: RTCPeerConnection,
        channel: RTCDataChannel,
        outbound_track: QueuedPcmAudioTrack,
        event_queue: asyncio.Queue[VoiceWireEvent],
        output_audio_queue: asyncio.Queue[bytes],
        inbound_audio_tasks: set[asyncio.Task[None]],
        on_local_close: Callable[[], None] | None = None,
        on_release: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._session_id = session_id
        self._protocol: LiveWireProtocol = protocol
        self._engine_name = engine_name
        self._pc = pc
        self._channel = channel
        self._outbound_track = outbound_track
        self._event_queue = event_queue
        self._output_audio_queue = output_audio_queue
        self._inbound_audio_tasks = inbound_audio_tasks
        self._on_local_close = on_local_close
        self._on_release = on_release
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def protocol(self) -> str:
        return self._protocol

    @property
    def engine_name(self) -> str:
        return self._engine_name

    @property
    def is_connected(self) -> bool:
        return (
            not self._closed
            and self._channel.readyState == "open"
            and self._pc.connectionState not in ("closed", "failed")
        )

    @property
    def outbound_track(self) -> QueuedPcmAudioTrack:
        return self._outbound_track

    @property
    def buffered_output_audio_frames(self) -> int:
        return self._output_audio_queue.qsize()

    def push_input_audio(self, pcm_bytes: bytes, *, pad_tail: bool = False) -> int:
        if self._closed:
            return 0
        return self._outbound_track.push_pcm(pcm_bytes, pad_tail=pad_tail)

    def clear_input_audio(self) -> None:
        self._outbound_track.clear()

    def clear_output_audio(self) -> None:
        _drain_queue(self._output_audio_queue)

    def _send_wire_event(self, event: dict[str, Any]) -> None:
        if self._closed or self._channel.readyState != "open":
            raise VoiceConnectionError("Cannot send voice wire frame: oai-events is not open")
        self._channel.send(serialize_wire_event(event))

    def send_speakable(
        self,
        text: str,
        delegation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        frames = encode_speakable_append(
            text, delegation_id=delegation_id, protocol=self._protocol
        )
        for frame in frames:
            self._send_wire_event(frame)
        return frames

    def send_commentary(
        self,
        text: str,
        delegation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        frames = encode_commentary_append(
            text, delegation_id=delegation_id, protocol=self._protocol
        )
        for frame in frames:
            self._send_wire_event(frame)
        return frames

    def pause_input_audio(self) -> None:
        self._send_wire_event(encode_input_audio_pause(protocol=self._protocol))

    def resume_input_audio(self) -> None:
        self._send_wire_event(encode_input_audio_resume(protocol=self._protocol))

    async def next_event(self, *, timeout_s: float | None = None) -> VoiceWireEvent:
        if timeout_s is None:
            return await self._event_queue.get()
        return await asyncio.wait_for(self._event_queue.get(), timeout=timeout_s)

    async def next_output_audio(self, *, timeout_s: float | None = None) -> bytes:
        if timeout_s is None:
            return await self._output_audio_queue.get()
        return await asyncio.wait_for(self._output_audio_queue.get(), timeout=timeout_s)

    async def close(self) -> None:
        """Gracefully send ``session.close``, close WebRTC, and discard all audio buffers.

        Cancellation-safe: shares one cleanup task so WebRTC tracks and peer connection
        are always disposed even if a caller cancels during the graceful flush delay.
        """
        if self._close_task is None:
            self._closed = True
            if self._on_local_close is not None:
                self._on_local_close()
            self._close_task = asyncio.create_task(
                self._close_impl(), name=f"gpt-live-close-{self._session_id}"
            )
        await asyncio.shield(self._close_task)

    async def _close_impl(self) -> None:
        try:
            # Best-effort graceful close before shutting down transport.
            if self._channel.readyState == "open":
                try:
                    self._channel.send(serialize_wire_event(encode_session_close()))
                    # Yield briefly so SCTP flushes the close message before teardown.
                    await asyncio.sleep(0.05)
                except Exception:
                    pass
        finally:
            self._outbound_track.stop()
            _drain_queue(self._output_audio_queue)

            tasks = list(self._inbound_audio_tasks)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self._inbound_audio_tasks.clear()

            await self._pc.close()
            _drain_queue(self._output_audio_queue)

            release_cb = self._on_release
            self._on_release = None
            if release_cb is not None:
                try:
                    await release_cb()
                except Exception:
                    pass


class GptLiveEngine(VoiceEngine):
    """Headless GPT-Live engine using whatever credentials Hermes is configured with."""

    name = "gpt-live"

    def __init__(
        self,
        hermes_client: HermesClient,
        config: BridgeConfig,
        *,
        rtc_configuration: RTCConfiguration | None = None,
        connect_timeout_s: float = 15.0,
        max_input_audio_frames: int = 600,
        max_output_audio_frames: int = 250,
    ) -> None:
        self._hermes = hermes_client
        self._config = config
        self._rtc_configuration = rtc_configuration
        self._connect_timeout_s = connect_timeout_s
        self._max_input_audio_frames = max_input_audio_frames
        self._max_output_audio_frames = max_output_audio_frames

    def update_config(self, config: BridgeConfig) -> None:
        """Apply updated runtime bridge configuration (e.g. persona toggle)."""
        self._config = config

    async def check_preflight(self) -> VoiceLiveStatus:
        """Verify Hermes reports ``gpt-live`` available under the profile's configured auth."""
        status = await self._hermes.get_voice_live_status()
        entry = status.engines.get(self.name)
        if entry is None:
            raise SubscriptionAuthError(
                "Preflight failed: Hermes voice-live status does not include 'gpt-live' engine"
            )
        if entry.available is not True:
            reason = f": {entry.reason}" if entry.reason else ""
            raise SubscriptionAuthError(
                f"Preflight failed: Hermes gpt-live engine is not available{reason}"
            )
        return status

    async def connect(
        self,
        context: VoiceSessionContext | None = None,
    ) -> GptLiveConnection:
        """Preflight, negotiate WebRTC SDP with Hermes, and open ``oai-events`` DataChannel."""
        await self.check_preflight()

        pc = (
            RTCPeerConnection(configuration=self._rtc_configuration)
            if self._rtc_configuration is not None
            else RTCPeerConnection()
        )
        outbound_track = QueuedPcmAudioTrack(max_buffered_frames=self._max_input_audio_frames)
        event_queue: asyncio.Queue[VoiceWireEvent] = asyncio.Queue()
        output_audio_queue: asyncio.Queue[bytes] = asyncio.Queue(
            maxsize=self._max_output_audio_frames
        )
        inbound_audio_tasks: set[asyncio.Task[None]] = set()
        channel_open = asyncio.Event()
        closed_emitted = False

        def _mark_closed_emitted() -> None:
            nonlocal closed_emitted
            closed_emitted = True

        def _emit_connection_lost() -> None:
            nonlocal closed_emitted
            if closed_emitted:
                return
            closed_emitted = True
            event_queue.put_nowait(SessionClosedEvent(reason="connection_lost", raw={}))

        pc.addTrack(outbound_track)
        channel = pc.createDataChannel(OAI_EVENTS_CHANNEL_LABEL)

        @channel.on("open")
        def _on_channel_open() -> None:
            channel_open.set()

        @channel.on("close")
        def _on_channel_close() -> None:
            _emit_connection_lost()

        @pc.on("connectionstatechange")
        def _on_connection_state_change() -> None:
            if pc.connectionState in ("failed", "closed"):
                _emit_connection_lost()

        @channel.on("message")
        def _on_channel_message(message: str | bytes) -> None:
            try:
                decoded = decode_wire_event(message)
            except ProtocolViolationError as exc:
                event_queue.put_nowait(
                    WireErrorEvent(code="protocol_violation", message=str(exc), raw={})
                )
                return
            if decoded is not None:
                if isinstance(decoded, SessionClosedEvent):
                    _mark_closed_emitted()
                event_queue.put_nowait(decoded)

        @pc.on("track")
        def _on_remote_track(track: MediaStreamTrack) -> None:
            if track.kind != "audio":
                return
            task = asyncio.create_task(
                self._pump_remote_audio(track, output_audio_queue),
                name="gpt-live-remote-audio",
            )
            inbound_audio_tasks.add(task)
            task.add_done_callback(inbound_audio_tasks.discard)

        release_id: str | None = None
        try:
            offer = await pc.createOffer()
            await pc.setLocalDescription(offer)
            await self._wait_ice_gathering_complete(pc, timeout_s=min(5.0, self._connect_timeout_s))

            if pc.localDescription is None or not pc.localDescription.sdp:
                raise VoiceConnectionError("Failed to generate local WebRTC SDP offer")

            # Preserve SDP byte-exact (including trailing CRLF).
            sdp_offer = pc.localDescription.sdp
            history = build_initial_history(
                context,
                inject_developer_persona=self._config.inject_developer_persona,
                default_persona=self._config.developer_persona,
            )

            resp = await self._hermes.create_voice_live_session(sdp_offer, history=history)
            release_id = resp.release_id

            if resp.engine is not None and resp.engine != self.name:
                raise SubscriptionAuthError(
                    f"Refusing voice-live session with unexpected engine {resp.engine!r}; "
                    f"expected {self.name!r}"
                )
            wire_protocol = parse_wire_protocol(resp.protocol)
            if not resp.ok or not resp.sdp_answer:
                raise VoiceConnectionError("Hermes returned an incomplete voice-live SDP answer")

            await pc.setRemoteDescription(
                RTCSessionDescription(sdp=resp.sdp_answer, type="answer")
            )

            if channel.readyState != "open":
                await asyncio.wait_for(channel_open.wait(), timeout=self._connect_timeout_s)

            captured_release_id = release_id
            release_id = None

            async def _release_on_close() -> None:
                if captured_release_id:
                    await self._hermes.release_voice_live_session(
                        captured_release_id, engine=resp.engine or self.name
                    )

            return GptLiveConnection(
                session_id=resp.session_id or "",
                protocol=wire_protocol,
                engine_name=resp.engine or self.name,
                pc=pc,
                channel=channel,
                outbound_track=outbound_track,
                event_queue=event_queue,
                output_audio_queue=output_audio_queue,
                inbound_audio_tasks=inbound_audio_tasks,
                on_local_close=_mark_closed_emitted,
                on_release=_release_on_close if captured_release_id else None,
            )
        except BaseException:
            outbound_track.stop()
            _drain_queue(output_audio_queue)
            for task in list(inbound_audio_tasks):
                task.cancel()
            if inbound_audio_tasks:
                await asyncio.gather(*inbound_audio_tasks, return_exceptions=True)
            inbound_audio_tasks.clear()
            await pc.close()
            if release_id:
                try:
                    await self._hermes.release_voice_live_session(release_id, engine=self.name)
                except Exception:
                    pass
            raise

    async def _wait_ice_gathering_complete(
        self,
        pc: RTCPeerConnection,
        *,
        timeout_s: float,
    ) -> None:
        if pc.iceGatheringState == "complete":
            return
        done = asyncio.Event()

        @pc.on("icegatheringstatechange")
        def _on_state_change() -> None:
            if pc.iceGatheringState == "complete":
                done.set()

        try:
            await asyncio.wait_for(done.wait(), timeout=timeout_s)
        except TimeoutError:
            pass

    async def _pump_remote_audio(
        self,
        track: MediaStreamTrack,
        output_audio_queue: asyncio.Queue[bytes],
    ) -> None:
        resampler = PcmOutputResampler()
        try:
            while True:
                frame = await track.recv()
                pcm_bytes = resampler.resample(frame)
                if pcm_bytes:
                    _put_bounded_drop_oldest(output_audio_queue, pcm_bytes)
        except (MediaStreamError, asyncio.CancelledError):
            return
