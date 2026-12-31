"""End-to-end protocol-seam tests for Room Audio Transport, pre-connect buffering, and barge-in."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from hermes_voice_bridge.app import BridgeServer
from hermes_voice_bridge.config import BridgeConfig
from hermes_voice_bridge.coordinator.session import (
    CoordinatorControl,
    DefaultRoomSessionProvider,
    NullResiliencePolicy,
    RoomSessionHandle,
)
from hermes_voice_bridge.hermes.models import (
    HermesEvent,
    HermesServerRequest,
    VoiceLiveStatus,
)
from hermes_voice_bridge.voice.audio import generate_pcm16_tone
from hermes_voice_bridge.voice.engine import (
    LiveVoiceConnection,
    VoiceEngine,
    VoiceSessionContext,
)
from hermes_voice_bridge.voice.frameless_bidi import (
    DelegationCreatedEvent,
    InputTranscriptEvent,
    OutputTranscriptEvent,
    SessionStartedEvent,
    VoiceWireEvent,
)
from tests.harness.fake_hermes import FakeHermesServer, FakeSessionState
from tests.harness.room_client import SimulatedRoomClient


class _DeterministicVoiceConnection(LiveVoiceConnection):
    """In-memory LiveVoiceConnection capturing exact PCM16 chunks for byte-exact FIFO tests."""

    def __init__(self) -> None:
        self._connected = True
        self.received_audio_chunks: list[bytes] = []
        self.speakable_texts: list[tuple[str, str | None]] = []
        self.commentary_texts: list[tuple[str, str | None]] = []
        self.event_queue: asyncio.Queue[VoiceWireEvent] = asyncio.Queue()
        self.output_audio_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.clear_output_calls: int = 0

    @property
    def session_id(self) -> str:
        return "det_voice_1"

    @property
    def protocol(self) -> str:
        return "frameless_bidi"

    @property
    def engine_name(self) -> str:
        return "deterministic"

    @property
    def is_connected(self) -> bool:
        return self._connected

    def push_input_audio(self, pcm_bytes: bytes, *, pad_tail: bool = False) -> int:
        if self._connected and pcm_bytes:
            self.received_audio_chunks.append(pcm_bytes)
            return 1
        return 0

    def clear_input_audio(self) -> None:
        return None

    def clear_output_audio(self) -> None:
        self.clear_output_calls += 1
        while not self.output_audio_queue.empty():
            try:
                self.output_audio_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    def send_speakable(self, text: str, delegation_id: str | None = None) -> list[dict[str, Any]]:
        self.speakable_texts.append((text, delegation_id))
        self.event_queue.put_nowait(
            OutputTranscriptEvent(text=text, start_ms=0, end_ms=100, item_id="out_det", raw={})
        )
        self.output_audio_queue.put_nowait(generate_pcm16_tone(60, frequency_hz=520.0))
        return [{"type": "delegation.context.append", "channel": "speakable", "text": text}]

    def send_commentary(self, text: str, delegation_id: str | None = None) -> list[dict[str, Any]]:
        self.commentary_texts.append((text, delegation_id))
        return [{"type": "delegation.context.append", "channel": "commentary", "text": text}]

    def pause_input_audio(self) -> None:
        return None

    def resume_input_audio(self) -> None:
        return None

    async def next_event(self, *, timeout_s: float | None = None) -> VoiceWireEvent:
        if timeout_s is None:
            return await self.event_queue.get()
        return await asyncio.wait_for(self.event_queue.get(), timeout=timeout_s)

    async def next_output_audio(self, *, timeout_s: float | None = None) -> bytes:
        if timeout_s is None:
            return await self.output_audio_queue.get()
        return await asyncio.wait_for(self.output_audio_queue.get(), timeout=timeout_s)

    async def close(self) -> None:
        self._connected = False
        self.clear_output_audio()


class _GatedVoiceEngine(VoiceEngine):
    """Controllable VoiceEngine whose connect() pauses on an asyncio.Event."""

    name = "deterministic"

    def __init__(self) -> None:
        self.connect_started = asyncio.Event()
        self.allow_connect = asyncio.Event()
        self.connections: list[_DeterministicVoiceConnection] = []
        self.contexts: list[VoiceSessionContext | None] = []

    async def check_preflight(self) -> VoiceLiveStatus:
        return VoiceLiveStatus(engines={})

    async def connect(self, context: VoiceSessionContext | None = None) -> LiveVoiceConnection:
        self.contexts.append(context)
        self.connect_started.set()
        await self.allow_connect.wait()
        conn = _DeterministicVoiceConnection()
        conn.event_queue.put_nowait(SessionStartedEvent(session_id=conn.session_id, raw={}))
        self.connections.append(conn)
        return conn


async def test_healthz_and_static_simulator_assets_no_direct_gpt_live() -> None:
    async with FakeHermesServer(token="tok") as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        async with BridgeServer(cfg, host="127.0.0.1", port=0) as bridge:
            async with aiohttp.ClientSession() as http:
                async with http.get(f"{bridge.base_url}/healthz") as resp:
                    assert resp.status == 200
                    body = await resp.json()
                    assert body["ok"] is True
                    assert body["state"] == "idle"
                    assert body["active_room_id"] is None

                async with http.get(f"{bridge.base_url}/") as resp:
                    assert resp.status == 200
                    html = await resp.text()
                    assert "Hermes Voice Bridge" in html
                    assert "/static/app.js" in html

                async with http.get(f"{bridge.base_url}/static/app.js") as resp:
                    assert resp.status == 200
                    js = await resp.text()
                    assert "/ws/room/" in js
                    assert "playback_flush" in js
                    assert "createOscillator" in js
                    # Browser simulator MUST NEVER connect directly to GPT-Live / OpenAI.
                    assert "realtime/calls" not in js
                    assert "api.openai.com" not in js
                    assert "chatgpt.com" not in js

                async with http.get(f"{bridge.base_url}/static/audio-worklet.js") as resp:
                    assert resp.status == 200
                    worklet = await resp.text()
                    assert "pcm24k-capture-processor" in worklet

                async with http.get(f"{bridge.base_url}/static/style.css") as resp:
                    assert resp.status == 200


async def test_preconnect_pcm16_fifo_order_zero_loss_zero_duplication() -> None:
    """Wake + early PCM16 chunks arriving during connect flush in exact FIFO order before live audio."""
    engine = _GatedVoiceEngine()
    async with FakeHermesServer(token="tok") as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            voice_engine=engine,
            delegation_settle_s=0.05,
        ) as bridge:
            async with SimulatedRoomClient(
                bridge.base_url, "kitchen", device_id="kitchen-dev-1"
            ) as client:
                # Audio sent before wake is ignored (zero ambient audio transmission).
                await client.send_audio(b"\x99\x99" * 16)

                # Wake enters connecting; VoiceEngine.connect() is paused on allow_connect.
                await client.wake()
                await client.wait_for_state("connecting")
                await asyncio.wait_for(engine.connect_started.wait(), timeout=5.0)

                # Stream labeled PCM16 chunks IMMEDIATELY while still connecting.
                c1 = b"\x01\x00" * 480
                c2 = b"\x02\x00" * 480
                c3 = b"\x03\x00" * 480
                await client.send_audio(c1)
                await client.send_audio(c2)
                await client.send_audio(c3)

                # Wait briefly until bridge WS loop has buffered all three chunks.
                for _ in range(50):
                    if bridge.coordinator.active_preconnect_buffered_bytes == len(c1) + len(c2) + len(c3):
                        break
                    await asyncio.sleep(0.01)
                assert bridge.coordinator.active_preconnect_buffered_bytes == len(c1) + len(c2) + len(c3)

                # Allow VoiceEngine.connect() to complete; buffered chunks flush in exact FIFO order.
                engine.allow_connect.set()
                await client.wait_for_state("listening")

                # Pre-connect buffer MUST be cleared immediately upon delivery.
                assert bridge.coordinator.active_preconnect_buffered_bytes == 0

                # Now stream live PCM16 chunks after connect.
                c4 = b"\x04\x00" * 480
                c5 = b"\x05\x00" * 480
                await client.send_audio(c4)
                await client.send_audio(c5)

                conn = engine.connections[0]
                for _ in range(50):
                    if len(conn.received_audio_chunks) >= 5:
                        break
                    await asyncio.sleep(0.01)

                assert conn.received_audio_chunks == [c1, c2, c3, c4, c5]
                # Pre-wake ambient audio was never forwarded.
                assert b"\x99\x99" not in b"".join(conn.received_audio_chunks)

                await client.hangup()
                await client.wait_for_control("session_ended")
                await client.wait_for_state("idle", start_index=len(client.all_control_frames) - 2)


async def test_e2e_spoken_request_delegation_and_streamed_pcm16_reply() -> None:
    """Full end-to-end WebSocket + WebRTC loopback + FakeHermesServer delegation cycle."""
    async with FakeHermesServer(
        token="e2e-tok",
        transcript_fragments=["What is the weather", "in Lisbon today?"],
    ) as hermes_srv:
        hermes_srv.default_reply_template = (
            "It is twenty two degrees and sunny in Lisbon. Enjoy your afternoon!"
        )
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="e2e-tok")
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            delegation_settle_s=0.05,
        ) as bridge:
            async with SimulatedRoomClient(
                bridge.base_url, "kitchen", device_id="kitchen-speaker"
            ) as client:
                # One-breath wake + immediate pre-connect PCM16 tone audio.
                await client.wake()
                await client.send_audio(
                    generate_pcm16_tone(duration_ms=360, frequency_hz=440.0, amplitude=0.35)
                )

                await client.wait_for_state("connecting")
                await client.wait_for_state("listening")
                await client.wait_for_state("thinking")
                await client.wait_for_state("speaking")

                # Wait for both streamed sentences to arrive at the room client.
                await client.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Enjoy your afternoon!" in f.get("text", ""),
                )

                # Wait for real resampled 24 kHz mono PCM16 downlink audio from GPT-Live peer.
                downlink_pcm = await client.wait_for_audio_bytes(960 * 3, timeout_s=10.0)
                assert len(downlink_pcm) >= 960 * 3

                # Verify transcripts were relayed to the room client.
                user_texts = [t["text"] for t in client.transcripts if t["speaker"] == "user"]
                assistant_texts = [
                    t["text"] for t in client.transcripts if t["speaker"] == "assistant"
                ]
                assert "What is the weather" in user_texts
                assert "in Lisbon today?" in user_texts
                combined_assistant = " ".join(assistant_texts)
                assert "Lisbon" in combined_assistant
                assert "Enjoy your afternoon!" in combined_assistant

                # Verify Hermes received surface="voice-live" and room/device voice_context.
                assert len(hermes_srv.submitted_prompts) == 1
                submitted = hermes_srv.submitted_prompts[0]
                assert submitted["surface"] == "voice-live"
                assert submitted["text"] == "What is the weather in Lisbon today?"
                assert "Room: kitchen" in submitted["voice_context"]
                assert "Device: kitchen-speaker" in submitted["voice_context"]

                # playback_done transitions speaking -> listening.
                idx_before = len(client.all_control_frames)
                await client.playback_done()
                await client.wait_for_state("listening", start_index=idx_before)

                # Hang up cleanly.
                await client.hangup()
                ended = await client.wait_for_control("session_ended")
                assert ended["reason"] == "client_hangup"
                assert hermes_srv.last_peer is not None
                assert hermes_srv.last_peer.session_close_received is True


async def test_subscription_error_fails_closed_emits_alert_and_discards_preconnect_audio() -> None:
    """Unavailable GPT-Live engine fails with zero SDP calls and emits local alert."""
    async with FakeHermesServer(token="tok") as hermes_srv:
        hermes_srv.voice_live_status["engines"]["gpt-live"]["available"] = False

        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        async with BridgeServer(cfg, host="127.0.0.1", port=0) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "office") as client:
                await client.wake()
                await client.send_audio(generate_pcm16_tone(200))

                alert = await client.wait_for_control("alert", timeout_s=5.0)
                assert alert["code"] == "subscription_unavailable"
                assert "unavailable" in alert["message"].lower()

                ended = await client.wait_for_control("session_ended", timeout_s=5.0)
                assert ended["reason"] == "subscription_unavailable"
                assert client.current_state == "idle"

                # Zero GPT-Live SDP negotiation attempts or WebRTC peers created.
                assert hermes_srv.session_requests == []
                assert hermes_srv.peers == []
                assert bridge.coordinator.active_preconnect_buffered_bytes == 0


async def test_api_key_profile_room_wake_delegation_and_reply_roundtrip() -> None:
    """Room speaker works seamlessly when Hermes profile uses OpenAI API key + live dialect."""
    async with FakeHermesServer(
        token="tok",
        transcript_fragments=["Check the living room temperature"],
    ) as hermes_srv:
        hermes_srv.voice_live_status = {
            "engines": {
                "gpt-live": {
                    "available": True,
                    "auth": "api_key",
                    "source": "OpenAI API key",
                    "model": "gpt-live-1.2",
                    "voice": "cedar",
                }
            }
        }
        hermes_srv.session_protocol = None  # OpenAI Live API dialect
        hermes_srv.default_reply_template = "Living room is 22 degrees, sir."

        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="tok",
            hermes_profile="alfred",
        )
        async with BridgeServer(cfg, host="127.0.0.1", port=0) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "living_room") as client:
                await client.wake()
                await client.wait_for_state("listening", timeout_s=5.0)
                await client.send_audio(generate_pcm16_tone(350))

                await client.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "22 degrees" in f.get("text", ""),
                    timeout_s=10.0,
                )
                downlink_pcm = await client.wait_for_audio_bytes(960 * 3, timeout_s=10.0)
                assert len(downlink_pcm) >= 960 * 3
                assert hermes_srv.submitted_prompts
                assert "Check the living room temperature" in hermes_srv.submitted_prompts[0]["text"]

                await client.hangup()
                ended = await client.wait_for_control("session_ended", timeout_s=5.0)
                assert ended["reason"] == "client_hangup"


async def test_hangup_while_connecting_cancels_cleanly_and_clears_buffer() -> None:
    """Hanging up during WebRTC negotiation discards buffered audio and returns to idle."""
    engine = _GatedVoiceEngine()
    async with FakeHermesServer(token="tok") as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        async with BridgeServer(cfg, host="127.0.0.1", port=0, voice_engine=engine) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen") as client:
                await client.wake()
                await client.wait_for_state("connecting")
                await asyncio.wait_for(engine.connect_started.wait(), timeout=5.0)
                await client.send_audio(b"\x07\x00" * 480)

                for _ in range(50):
                    if bridge.coordinator.active_preconnect_buffered_bytes > 0:
                        break
                    await asyncio.sleep(0.01)
                assert bridge.coordinator.active_preconnect_buffered_bytes == 960

                await client.hangup()
                ended = await client.wait_for_control("session_ended")
                assert ended["reason"] == "client_hangup"
                assert client.current_state == "idle"
                assert bridge.coordinator.active_preconnect_buffered_bytes == 0
                assert engine.connections == []


async def test_second_room_wake_switches_active_device_cleanly() -> None:
    """Waking a second room ends the first room's live voice connection cleanly."""
    async with FakeHermesServer(token="tok", auto_trigger_delegation=False) as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        async with BridgeServer(cfg, host="127.0.0.1", port=0) as bridge:
            async with (
                SimulatedRoomClient(bridge.base_url, "kitchen") as kitchen,
                SimulatedRoomClient(bridge.base_url, "office") as office,
            ):
                await kitchen.wake()
                await kitchen.wait_for_state("listening")
                assert bridge.coordinator.active_room_id == "kitchen"

                await office.wake()
                await office.wait_for_state("listening")
                ended = await kitchen.wait_for_control("session_ended")
                assert ended["reason"] == "switched_room"
                assert kitchen.current_state == "idle"
                assert bridge.coordinator.active_room_id == "office"

                await office.hangup()
                await office.wait_for_control("session_ended")


async def test_barge_in_flushes_playback_drops_late_deltas_and_interrupts_hermes() -> None:
    """Barge-in sends immediate playback_flush, calls session.interrupt, and drops stale deltas."""
    release_late_delta = asyncio.Event()
    first_delta_sent = asyncio.Event()

    async def slow_streaming_prompt(
        server: FakeHermesServer,
        ws: web.WebSocketResponse,
        state: FakeSessionState,
        prompt_record: dict[str, Any],
    ) -> None:
        sid = state.session_id
        await server.send_ws_notification(ws, "status.update", {"session_id": sid, "status": "thinking"})
        await server.send_ws_notification(ws, "message.start", {"session_id": sid})
        if "first" in prompt_record["text"].lower():
            await server.send_ws_notification(
                ws,
                "message.delta",
                {"session_id": sid, "delta": "First sentence being spoken right now. "},
            )
            first_delta_sent.set()
            await release_late_delta.wait()
            # Emit a late delta + complete from the superseded turn after barge-in!
            await server.send_ws_notification(
                ws,
                "message.delta",
                {"session_id": sid, "delta": "STALE_LATE_SENTENCE should never be spoken."},
            )
            await server.send_ws_notification(
                ws,
                "message.complete",
                {
                    "session_id": sid,
                    "text": "First sentence being spoken right now. STALE_LATE_SENTENCE should never be spoken.",
                },
            )
        else:
            reply = "Fresh reply after barge-in."
            await server.send_ws_notification(ws, "message.delta", {"session_id": sid, "delta": reply})
            await server.send_ws_notification(ws, "message.complete", {"session_id": sid, "text": reply})

    async with FakeHermesServer(
        token="barge-tok",
        auto_trigger_delegation=False,
    ) as hermes_srv:
        hermes_srv.prompt_behavior = slow_streaming_prompt
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="barge-tok")
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            delegation_settle_s=0.04,
            delegation_hold_max_s=0.2,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen") as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None

                # Turn 1: user asks first question; Hermes streams first sentence and pauses.
                peer.emit_transcript_and_delegation(["Tell me the first long story"], delegation_id="del_1")
                await asyncio.wait_for(first_delta_sent.wait(), timeout=5.0)
                await client.wait_for_state("speaking")

                # User barges in via explicit client frame while assistant is speaking!
                idx_before_barge = len(client.all_control_frames)
                await client.barge_in()

                await client.wait_for_control("playback_flush", start_index=idx_before_barge)
                await client.wait_for_state("listening", start_index=idx_before_barge)

                # Hermes MUST have received session.interrupt with execution_generation == 1.
                assert ("session.interrupt", {
                    "session_id": next(iter(hermes_srv.sessions.keys())),
                    "execution_generation": 1,
                }) in hermes_srv.control_calls

                # Now release the late delta from the superseded turn — MUST be dropped!
                release_late_delta.set()
                await asyncio.sleep(0.1)

                # Verify stale text was NEVER sent to GPT-Live or spoken to the room client.
                all_raw_to_peer = "\n".join(peer.received_raw_frames)
                assert "STALE_LATE_SENTENCE" not in all_raw_to_peer
                assert all("STALE_LATE_SENTENCE" not in t["text"] for t in client.transcripts)

                # Turn 2: follow-up request works cleanly with interrupted=True.
                peer.emit_transcript_and_delegation(["Never mind give me the short answer"], delegation_id="del_2")
                await client.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Fresh reply after barge-in." in f.get("text", ""),
                )
                assert hermes_srv.submitted_prompts[1]["interrupted"] is True

                # Also verify barge-in triggered automatically by incoming InputTranscriptEvent while speaking!
                idx_before_voice_barge = len(client.all_control_frames)
                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "in_barge", "text": "Stop there"},
                        "start_ms": 1000,
                        "end_ms": 1200,
                    }
                )
                await client.wait_for_control("playback_flush", start_index=idx_before_voice_barge)
                await client.wait_for_state("listening", start_index=idx_before_voice_barge)

                await client.hangup()
                await client.wait_for_control("session_ended")


async def test_mid_sentence_pause_hold_and_mid_turn_aside_correction_e2e() -> None:
    """Mid-sentence pause combines into one prompt; mid-delegation user speech steers Hermes."""
    finish_turn = asyncio.Event()

    async def waiting_prompt(
        server: FakeHermesServer,
        ws: web.WebSocketResponse,
        state: FakeSessionState,
        prompt_record: dict[str, Any],
    ) -> None:
        sid = state.session_id
        await server.send_ws_notification(ws, "status.update", {"session_id": sid, "status": "thinking"})
        await finish_turn.wait()
        await server.send_ws_notification(
            ws,
            "message.complete",
            {"session_id": sid, "text": "Twenty two degrees Celsius."},
        )

    async with FakeHermesServer(token="aside-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.prompt_behavior = waiting_prompt
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="aside-tok")
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            delegation_settle_s=0.15,
            delegation_hold_max_s=0.6,
            aside_settle_s=0.1,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "office") as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None

                # Emit first half + delegation.created, pause 60ms (< 150ms settle), then emit second half.
                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "in_1", "text": "Check the temperature"},
                        "start_ms": 0,
                        "end_ms": 300,
                    }
                )
                peer.send_wire_event(
                    {
                        "type": "delegation.created",
                        "item": {"id": "del_temp", "type": "delegation", "target": "client"},
                    }
                )
                await asyncio.sleep(0.06)
                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "in_2", "text": "in Lisbon right now"},
                        "start_ms": 400,
                        "end_ms": 700,
                    }
                )

                await client.wait_for_state("thinking")
                assert len(hermes_srv.submitted_prompts) == 1
                assert (
                    hermes_srv.submitted_prompts[0]["text"]
                    == "Check the temperature in Lisbon right now"
                )

                # While Hermes is still working, user utters an aside with NO delegation.created.
                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "in_aside", "text": "actually make that Celsius"},
                        "start_ms": 1200,
                        "end_ms": 1600,
                    }
                )

                for _ in range(50):
                    if any(method == "session.steer" for method, _ in hermes_srv.control_calls):
                        break
                    await asyncio.sleep(0.02)

                steer_calls = [
                    params
                    for method, params in hermes_srv.control_calls
                    if method == "session.steer"
                ]
                assert len(steer_calls) == 1
                assert steer_calls[0]["text"] == "actually make that Celsius"
                assert steer_calls[0]["execution_generation"] == 1

                finish_turn.set()
                await client.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Celsius" in f.get("text", ""),
                )

                await client.hangup()
                await client.wait_for_control("session_ended")


async def test_zero_audio_files_written_to_disk_during_full_lifecycle(tmp_path: Path) -> None:
    """Verify zero permanent or temporary audio files are written anywhere on disk."""
    audio_exts = {".wav", ".pcm", ".raw", ".ogg", ".opus", ".mp3", ".webm", ".flac"}
    cwd = Path(os.getcwd())

    def _snapshot_audio_files(root: Path) -> set[Path]:
        found: set[Path] = set()
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in (".git", ".venv", "__pycache__")]
            for name in filenames:
                if Path(name).suffix.lower() in audio_exts:
                    found.add(Path(dirpath) / name)
        return found

    before_cwd = _snapshot_audio_files(cwd)
    before_tmp = _snapshot_audio_files(tmp_path)

    async with FakeHermesServer(token="zero-disk-tok") as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="zero-disk-tok")
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            delegation_settle_s=0.04,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen") as client:
                await client.wake()
                await client.send_audio(generate_pcm16_tone(320))
                await client.wait_for_state("speaking")
                await client.wait_for_audio_bytes(960 * 2)
                await client.barge_in()
                await client.wait_for_control("playback_flush")
                await client.hangup()
                await client.wait_for_control("session_ended")

    assert _snapshot_audio_files(cwd) == before_cwd
    assert _snapshot_audio_files(tmp_path) == before_tmp


async def test_collaborator_hooks_for_tickets_3_and_4() -> None:
    """Verify RoomSessionProvider and ResiliencePolicy extension seams receive all lifecycle hooks."""
    recorded_hooks: list[str] = []
    approval_received = asyncio.Event()

    class RecordingRoomProvider(DefaultRoomSessionProvider):
        async def resolve_session(self, hermes, room_id, *, device_id=None) -> RoomSessionHandle:
            recorded_hooks.append(f"resolve:{room_id}:{device_id}")
            return await super().resolve_session(hermes, room_id, device_id=device_id)

        async def on_activity(self, room_id, hermes_session_id, *, device_id=None) -> None:
            recorded_hooks.append(f"activity:{room_id}")
            await super().on_activity(room_id, hermes_session_id, device_id=device_id)

        async def on_live_connection_ended(
            self, room_id, hermes_session_id, *, reason, delegation_active=False
        ) -> None:
            recorded_hooks.append(f"ended:{room_id}:{reason}")
            await super().on_live_connection_ended(
                room_id, hermes_session_id, reason=reason, delegation_active=delegation_active
            )

    class RecordingPolicy(NullResiliencePolicy):
        async def on_connection_opened(self, ctrl: CoordinatorControl) -> None:
            recorded_hooks.append(f"opened:{ctrl.room_id}")

        async def on_delegation_started(self, ctrl: CoordinatorControl, delegation) -> None:
            recorded_hooks.append(f"delegation_started:{delegation.delegation_id}")

        async def on_hermes_event(self, ctrl: CoordinatorControl, event: HermesEvent) -> None:
            if event.method == "tool.start":
                recorded_hooks.append("hermes_event:tool.start")

        async def on_delegation_completed(
            self, ctrl: CoordinatorControl, delegation_id: str, reply_text: str
        ) -> None:
            recorded_hooks.append(f"delegation_completed:{delegation_id}")

        async def on_server_request(
            self, ctrl: CoordinatorControl, request: HermesServerRequest
        ) -> None:
            recorded_hooks.append(f"server_request:{request.method}")
            approval_received.set()
            if request.request_id:
                await ctrl.hermes.approval_respond(
                    request.request_id, True, session_id=ctrl.hermes_session_id
                )

        async def on_playback_done(self, ctrl: CoordinatorControl) -> None:
            recorded_hooks.append("playback_done")

        async def on_connection_closed(self, ctrl: CoordinatorControl, reason: str) -> None:
            recorded_hooks.append(f"closed:{reason}")

    async def tool_and_approval_prompt(
        server: FakeHermesServer,
        ws: web.WebSocketResponse,
        state: FakeSessionState,
        prompt_record: dict[str, Any],
    ) -> None:
        sid = state.session_id
        await server.send_ws_notification(ws, "tool.start", {"session_id": sid, "tool": "timer"})
        decision = await server.send_server_request(
            ws,
            "approval",
            {"session_id": sid, "prompt": "Allow timer action?"},
        )
        assert decision["approved"] is True
        await server.send_ws_notification(
            ws, "message.complete", {"session_id": sid, "text": "Timer set."}
        )

    async with FakeHermesServer(token="hook-tok") as hermes_srv:
        hermes_srv.prompt_behavior = tool_and_approval_prompt
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="hook-tok")
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            room_provider=RecordingRoomProvider(),
            resilience_policy=RecordingPolicy(),
            delegation_settle_s=0.04,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen", device_id="dev-k") as client:
                await client.wake()
                await client.send_audio(generate_pcm16_tone(320))
                await asyncio.wait_for(approval_received.wait(), timeout=10.0)
                await client.wait_for_state("speaking")
                await client.playback_done()
                await client.hangup()
                await client.wait_for_control("session_ended")

    assert "resolve:kitchen:dev-k" in recorded_hooks
    assert "opened:kitchen" in recorded_hooks
    assert "activity:kitchen" in recorded_hooks
    assert "hermes_event:tool.start" in recorded_hooks
    assert "server_request:approval" in recorded_hooks
    assert "playback_done" in recorded_hooks
    assert "closed:client_hangup" in recorded_hooks
    assert "ended:kitchen:client_hangup" in recorded_hooks
