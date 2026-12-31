"""Real local aiortc loopback peer speaking ``frameless_bidi`` over ``oai-events``."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import numpy as np
from aiortc import (
    MediaStreamTrack,
    RTCDataChannel,
    RTCPeerConnection,
    RTCSessionDescription,
)
from aiortc.mediastreams import MediaStreamError

from hermes_voice_bridge.voice.audio import (
    PcmOutputResampler,
    QueuedPcmAudioTrack,
    generate_pcm16_tone,
)
from hermes_voice_bridge.voice.frameless_bidi import serialize_wire_event


class LoopbackGptLivePeer:
    """In-process WebRTC peer simulating a GPT-Live endpoint (``frameless_bidi`` or ``live``).

    Uses a real ``aiortc.RTCPeerConnection``, real RTP audio tracks, and the real
    ``oai-events`` DataChannel speaking either ``frameless_bidi`` or OpenAI ``live``.
    """

    def __init__(
        self,
        *,
        session_id: str | None = None,
        transcript_fragments: list[str] | None = None,
        delegation_id: str | None = None,
        auto_trigger_delegation: bool = True,
        audio_trigger_peak: int = 500,
        wire_protocol: str = "frameless_bidi",
    ) -> None:
        self.session_id = session_id or f"voice_sess_{uuid.uuid4().hex[:8]}"
        self.transcript_fragments = (
            list(transcript_fragments)
            if transcript_fragments is not None
            else ["What is the weather", "in Lisbon today?"]
        )
        self.delegation_id = delegation_id or f"del_{uuid.uuid4().hex[:8]}"
        self.auto_trigger_delegation = auto_trigger_delegation
        self.audio_trigger_peak = audio_trigger_peak
        self.wire_protocol = wire_protocol

        self._pc = RTCPeerConnection()
        self._outbound_track = QueuedPcmAudioTrack(max_buffered_frames=250)
        self._pc.addTrack(self._outbound_track)

        self._channel: RTCDataChannel | None = None
        self._channel_open = asyncio.Event()
        self._inbound_tasks: set[asyncio.Task[None]] = set()
        self._delegation_emitted = False
        self._closed = False

        # Observability for protocol-seam test assertions.
        self.received_raw_frames: list[str] = []
        self.received_events: list[dict[str, Any]] = []
        self.inbound_audio_frames: int = 0
        self.inbound_audio_bytes: int = 0
        self.inbound_non_silent_frames: int = 0
        self.session_close_received: bool = False
        self.pause_count: int = 0
        self.resume_count: int = 0

        @self._pc.on("datachannel")
        def _on_datachannel(channel: RTCDataChannel) -> None:
            if channel.label != "oai-events":
                return
            self._channel = channel

            @channel.on("message")
            def _on_message(message: str | bytes) -> None:
                raw_text = message.decode("utf-8") if isinstance(message, bytes) else message
                self._handle_client_frame(raw_text)

            def _mark_open() -> None:
                self._channel_open.set()
                self.send_wire_event(
                    {"type": "session.started", "session": {"id": self.session_id}}
                )

            if channel.readyState == "open":
                _mark_open()
            else:
                channel.on("open")(_mark_open)

        @self._pc.on("track")
        def _on_track(track: MediaStreamTrack) -> None:
            if track.kind != "audio":
                return
            task = asyncio.create_task(self._consume_inbound_audio(track))
            self._inbound_tasks.add(task)
            task.add_done_callback(self._inbound_tasks.discard)

    async def accept_offer(self, sdp_offer: str) -> str:
        """Accept a WebRTC SDP offer and return a gathered SDP answer."""
        await self._pc.setRemoteDescription(RTCSessionDescription(sdp=sdp_offer, type="offer"))
        answer = await self._pc.createAnswer()
        await self._pc.setLocalDescription(answer)
        await self._wait_ice_gathering_complete(timeout_s=5.0)
        assert self._pc.localDescription is not None
        return self._pc.localDescription.sdp

    def send_wire_event(self, payload: dict[str, Any]) -> None:
        """Send a ``frameless_bidi`` JSON event over ``oai-events``."""
        if self._channel is None or self._channel.readyState != "open":
            return
        self._channel.send(serialize_wire_event(payload))

    def emit_transcript_and_delegation(
        self,
        fragments: list[str] | None = None,
        *,
        delegation_id: str | None = None,
    ) -> None:
        """Emit transcript fragments followed by a client delegation trigger in ``wire_protocol``."""
        parts = fragments if fragments is not None else self.transcript_fragments
        start_ms = 100
        for idx, text in enumerate(parts):
            end_ms = start_ms + 300
            if self.wire_protocol == "live":
                self.send_wire_event(
                    {
                        "type": "session.input_transcript.delta",
                        "delta": text,
                        "start_ms": start_ms,
                        "end_ms": end_ms,
                    }
                )
            else:
                self.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": f"in_{idx}", "text": text},
                        "start_ms": start_ms,
                        "end_ms": end_ms,
                    }
                )
            start_ms = end_ms + 20

        if self.wire_protocol == "live":
            self.send_wire_event(
                {
                    "type": "session.delegation.created",
                    "delegation": {
                        "id": delegation_id or self.delegation_id,
                        "type": "delegation",
                        "target": "client",
                    },
                }
            )
        else:
            self.send_wire_event(
                {
                    "type": "delegation.created",
                    "item": {
                        "id": delegation_id or self.delegation_id,
                        "type": "delegation",
                        "target": "client",
                    },
                }
            )

    def push_output_audio_tone(self, *, duration_ms: int = 300, frequency_hz: float = 523.25) -> None:
        """Push synthetic 24 kHz mono PCM16 audio over the outbound WebRTC audio track."""
        pcm = generate_pcm16_tone(duration_ms=duration_ms, frequency_hz=frequency_hz, amplitude=0.35)
        self._outbound_track.push_pcm(pcm, pad_tail=True)

    def _handle_client_frame(self, raw_text: str) -> None:
        self.received_raw_frames.append(raw_text)
        try:
            event = json.loads(raw_text)
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return
        self.received_events.append(event)

        event_type = event.get("type")
        if event_type in ("delegation.context.append", "session.context.append"):
            channel = event.get("channel")
            content = event.get("content")
            if channel == "speakable" and isinstance(content, list):
                texts = [
                    item.get("text", "")
                    for item in content
                    if isinstance(item, dict) and isinstance(item.get("text"), str)
                ]
                spoken = "".join(texts)
                if spoken:
                    self.push_output_audio_tone(duration_ms=300)
                    self.send_wire_event(
                        {
                            "type": "output_transcript.added",
                            "item": {"id": f"out_{len(self.received_events)}", "text": spoken},
                            "start_ms": 0,
                            "end_ms": 300,
                        }
                    )
        elif event_type == "session.commentary.append":
            spoken = event.get("content")
            if isinstance(spoken, str) and spoken:
                self.push_output_audio_tone(duration_ms=300)
                self.send_wire_event(
                    {
                        "type": "session.output_transcript.delta",
                        "delta": spoken,
                        "start_ms": 0,
                        "end_ms": 300,
                    }
                )
        elif event_type in ("input_audio.pause", "session.input_audio.mute"):
            self.pause_count += 1
        elif event_type in ("input_audio.resume", "session.input_audio.unmute"):
            self.resume_count += 1
        elif event_type == "session.close":
            self.session_close_received = True
            self.send_wire_event({"type": "session.closed", "reason": "client_closed"})

    async def _consume_inbound_audio(self, track: MediaStreamTrack) -> None:
        resampler = PcmOutputResampler()
        try:
            while True:
                frame = await track.recv()
                pcm = resampler.resample(frame)
                if not pcm:
                    continue
                self.inbound_audio_frames += 1
                self.inbound_audio_bytes += len(pcm)
                samples = np.frombuffer(pcm, dtype="<i2")
                if samples.size > 0 and int(np.max(np.abs(samples))) >= self.audio_trigger_peak:
                    self.inbound_non_silent_frames += 1
                    if self.auto_trigger_delegation and not self._delegation_emitted:
                        self._delegation_emitted = True
                        await self._channel_open.wait()
                        self.emit_transcript_and_delegation()
        except (MediaStreamError, asyncio.CancelledError):
            return

    async def _wait_ice_gathering_complete(self, *, timeout_s: float) -> None:
        if self._pc.iceGatheringState == "complete":
            return
        done = asyncio.Event()

        @self._pc.on("icegatheringstatechange")
        def _on_state() -> None:
            if self._pc.iceGatheringState == "complete":
                done.set()

        try:
            await asyncio.wait_for(done.wait(), timeout=timeout_s)
        except TimeoutError:
            pass

    async def close(self) -> None:
        """Close the loopback peer and release all tracks and tasks."""
        if self._closed:
            return
        self._closed = True
        self._outbound_track.stop()
        tasks = list(self._inbound_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._inbound_tasks.clear()
        await self._pc.close()
