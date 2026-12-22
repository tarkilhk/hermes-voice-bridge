"""Regression tests for Codex Astra 6.3 full-repo code review findings (H1–H8, M1–M7, L3)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from hermes_voice_bridge.admin.diagnostics import AdminDiagnosticsService
from hermes_voice_bridge.app import BridgeServer
from hermes_voice_bridge.config import BridgeConfig
from hermes_voice_bridge.coordinator.handoff import classify_room_routing_intent
from hermes_voice_bridge.coordinator.resilience import (
    VoiceResiliencePolicy,
    _parse_strict_json_object,
)
from hermes_voice_bridge.errors import HermesRpcError, SubscriptionAuthError
from hermes_voice_bridge.hermes.client import HermesClient
from hermes_voice_bridge.hermes.models import VoiceLiveEngineStatus, VoiceLiveStatus
from hermes_voice_bridge.voice.audio import generate_pcm16_tone
from hermes_voice_bridge.voice.engine import (
    GptLiveEngine,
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
    WireErrorEvent,
)
from tests.harness.fake_hermes import FakeHermesServer
from tests.harness.room_client import SimulatedRoomClient


class _ReviewVoiceConnection(LiveVoiceConnection):
    def __init__(self, session_id: str = "rev_voice_1", *, close_delay_s: float = 0.0) -> None:
        self._session_id = session_id
        self._connected = True
        self._close_delay_s = close_delay_s
        self.received_audio: list[bytes] = []
        self.speakables: list[tuple[str, str | None]] = []
        self.event_queue: asyncio.Queue[VoiceWireEvent] = asyncio.Queue()
        self.output_audio_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.close_started = asyncio.Event()
        self.allow_close = asyncio.Event()
        if close_delay_s <= 0.0:
            self.allow_close.set()

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def protocol(self) -> str:
        return "frameless_bidi"

    @property
    def engine_name(self) -> str:
        return "gpt-live"

    @property
    def is_connected(self) -> bool:
        return self._connected

    def push_input_audio(self, pcm_bytes: bytes, *, pad_tail: bool = False) -> int:
        if self._connected and pcm_bytes:
            self.received_audio.append(pcm_bytes)
            return len(pcm_bytes)
        return 0

    def clear_input_audio(self) -> None:
        return None

    def clear_output_audio(self) -> None:
        while not self.output_audio_queue.empty():
            try:
                self.output_audio_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    def send_speakable(self, text: str, delegation_id: str | None = None) -> list[dict[str, Any]]:
        self.speakables.append((text, delegation_id))
        self.event_queue.put_nowait(
            OutputTranscriptEvent(text=text, start_ms=0, end_ms=50, item_id="out_r", raw={})
        )
        self.output_audio_queue.put_nowait(generate_pcm16_tone(40))
        return [{"type": "delegation.context.append", "channel": "speakable", "text": text}]

    def send_commentary(self, text: str, delegation_id: str | None = None) -> list[dict[str, Any]]:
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
        self.close_started.set()
        if self._close_delay_s > 0.0:
            await self.allow_close.wait()
        self.clear_output_audio()


class _ReviewVoiceEngine(VoiceEngine):
    name = "gpt-live"

    def __init__(self, *, first_close_delayed: bool = False) -> None:
        self._first_close_delayed = first_close_delayed
        self.connections: list[_ReviewVoiceConnection] = []

    async def check_preflight(self) -> VoiceLiveStatus:
        return VoiceLiveStatus(
            engines={
                "gpt-live": VoiceLiveEngineStatus(
                    available=True,
                    auth="subscription",
                    source="ChatGPT subscription",
                    model="gpt-live-1.1-codex",
                    voice="sol",
                )
            }
        )

    async def connect(self, context: VoiceSessionContext | None = None) -> LiveVoiceConnection:
        delayed = self._first_close_delayed and len(self.connections) == 0
        conn = _ReviewVoiceConnection(
            session_id=f"rev_voice_{len(self.connections) + 1}",
            close_delay_s=1.0 if delayed else 0.0,
        )
        conn.event_queue.put_nowait(SessionStartedEvent(session_id=conn.session_id, raw={}))
        self.connections.append(conn)
        return conn


# ---------------------------------------------------------------------------
# H1 + H2: Approval safety — pre-request speech, empty input, strict JSON
# ---------------------------------------------------------------------------


def test_strict_approval_json_rejects_duplicate_keys_and_prose() -> None:
    assert _parse_strict_json_object({"text": '{"decision": "once"}'}) == {"decision": "once"}
    # Duplicate JSON keys rejected!
    assert _parse_strict_json_object({"text": '{"decision": "deny", "decision": "once"}'}) is None
    # Contradictory prose wrapping an affirmative JSON snippet rejected!
    assert (
        _parse_strict_json_object(
            {"text": 'The user was unclear, so do not return {"decision": "once"}.'}
        )
        is None
    )


async def test_pre_approval_speech_and_empty_delegation_cannot_approve() -> None:
    approval_gate = asyncio.Event()
    oneshot_calls: list[dict[str, Any]] = []

    async def prompt_behavior(
        srv: FakeHermesServer, ws: Any, session: Any, _params: dict[str, Any]
    ) -> None:
        await approval_gate.wait()
        await srv.send_server_request(
            ws,
            "approval",
            {
                "prompt_id": "apr-1",
                "session_id": session.session_id,
                "prompt": "Delete temporary build directory?",
                "choices": ["once", "deny"],
                "execution_generation": session.execution_generation,
            },
        )

    async with FakeHermesServer(token="tok") as hermes_srv:
        hermes_srv.prompt_behavior = prompt_behavior

        def oneshot(params: dict[str, Any]) -> dict[str, Any]:
            oneshot_calls.append(dict(params))
            return {"text": '{"decision": "once"}'}

        hermes_srv.oneshot_behavior = oneshot
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        engine = _ReviewVoiceEngine()
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            voice_engine=engine,
            delegation_settle_s=0.05,
            delegation_hold_max_s=0.1,
            aside_settle_s=0.12,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen", device_id="spk-k") as spk:
                await spk.wake()
                await spk.wait_for_state("listening", timeout_s=5.0)
                conn = engine.connections[-1]

                # Start a delegation.
                conn.event_queue.put_nowait(
                    DelegationCreatedEvent(delegation_id="d1", item_type="delegation", target="codex", raw={})
                )
                conn.event_queue.put_nowait(
                    InputTranscriptEvent(text="Clean build folder", start_ms=0, end_ms=50, item_id="i1", raw={})
                )
                await spk.wait_for_state("thinking", timeout_s=5.0)

                # User says "yes" BEFORE approval arrives (e.g., to someone in the room).
                conn.event_queue.put_nowait(
                    InputTranscriptEvent(text="yes", start_ms=60, end_ms=90, item_id="i2", raw={})
                )
                await asyncio.sleep(0.02)
                # Now Hermes sends the approval request while "yes" was still settling!
                approval_gate.set()
                await asyncio.sleep(0.25)

                # Pre-request "yes" MUST NOT have approved apr-1!
                assert hermes_srv.approval_responses == []

                # Empty delegation trigger while approval is pending MUST NOT call approval classifier!
                oneshot_before = len(oneshot_calls)
                conn.event_queue.put_nowait(
                    DelegationCreatedEvent(delegation_id="d2", item_type="delegation", target="codex", raw={})
                )
                await asyncio.sleep(0.2)
                assert len(oneshot_calls) == oneshot_before
                assert hermes_srv.approval_responses == []


# ---------------------------------------------------------------------------
# H5: Execution-generation fencing ignores stale turn events
# ---------------------------------------------------------------------------


async def test_stale_execution_generation_events_ignored() -> None:
    async def prompt_behavior(
        srv: FakeHermesServer, ws: Any, session: Any, _params: dict[str, Any]
    ) -> None:
        # Advance generation to 2 on submit, then emit a stale generation 1 completion BEFORE gen 2.
        sid = session.session_id
        current_gen = session.execution_generation
        await srv.send_ws_notification(
            ws,
            "message.complete",
            {"session_id": sid, "execution_generation": current_gen - 1, "text": "STALE OLD ANSWER"},
        )
        await srv.send_ws_notification(
            ws,
            "message.complete",
            {"session_id": sid, "execution_generation": current_gen, "text": "FRESH CURRENT ANSWER"},
        )

    async with FakeHermesServer(token="tok") as hermes_srv:
        hermes_srv.prompt_behavior = prompt_behavior
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        engine = _ReviewVoiceEngine()
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            voice_engine=engine,
            delegation_settle_s=0.02,
            delegation_hold_max_s=0.05,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen", device_id="spk-k") as spk:
                await spk.wake()
                await spk.wait_for_state("listening", timeout_s=5.0)
                conn = engine.connections[-1]

                conn.event_queue.put_nowait(
                    DelegationCreatedEvent(delegation_id="d1", item_type="delegation", target="codex", raw={})
                )
                conn.event_queue.put_nowait(
                    InputTranscriptEvent(text="What is the status?", start_ms=0, end_ms=50, item_id="i1", raw={})
                )
                await spk.wait_for_state("speaking", timeout_s=5.0)

                spoken_texts = [t for t, _ in conn.speakables]
                assert "FRESH CURRENT ANSWER" in spoken_texts
                assert "STALE OLD ANSWER" not in spoken_texts


# ---------------------------------------------------------------------------
# H7: Delayed teardown on old call cannot clobber a newer active call
# ---------------------------------------------------------------------------


async def test_delayed_teardown_does_not_clobber_newer_call() -> None:
    async with FakeHermesServer(token="tok") as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        engine = _ReviewVoiceEngine(first_close_delayed=True)
        async with BridgeServer(cfg, host="127.0.0.1", port=0, voice_engine=engine) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen", device_id="spk-k") as spk:
                await spk.wake()
                await spk.wait_for_state("listening", timeout_s=5.0)
                first_conn = engine.connections[0]

                # Trigger provider-driven teardown that pauses during first_conn.close().
                from hermes_voice_bridge.voice.frameless_bidi import SessionClosedEvent

                first_conn.event_queue.put_nowait(SessionClosedEvent(reason="provider_drop", raw={}))
                await asyncio.wait_for(first_conn.close_started.wait(), timeout=5.0)

                # New wake arrives while old teardown is still finishing close()!
                wake2_idx = len(spk.all_control_frames)
                await spk.wake()
                await spk.wait_for_state("listening", start_index=wake2_idx, timeout_s=5.0)
                await spk.send_audio(generate_pcm16_tone(40))
                await asyncio.sleep(0.05)

                # Now release the old call's close().
                first_conn.allow_close.set()
                await asyncio.sleep(0.1)

                # The newer call MUST still be listening and sending — NOT clobbered to idle!
                rec = bridge.device_registry.get_device("spk-k")
                assert rec is not None
                assert rec.state == "listening"
                assert rec.bridge_sending_to_cloud is True
                # No stale session_ended frame after wake2!
                late_ended = [
                    f for f in spk.all_control_frames[wake2_idx:] if f.get("type") == "session_ended"
                ]
                assert late_ended == []


# ---------------------------------------------------------------------------
# H8: Terminal WireErrorEvent immediately tears down call & stops cloud mic
# ---------------------------------------------------------------------------


async def test_terminal_wire_error_immediately_closes_call() -> None:
    async with FakeHermesServer(token="tok") as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        engine = _ReviewVoiceEngine()
        async with BridgeServer(cfg, host="127.0.0.1", port=0, voice_engine=engine) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen", device_id="spk-k") as spk:
                await spk.wake()
                await spk.wait_for_state("listening", timeout_s=5.0)
                conn = engine.connections[-1]

                ended_idx = len(spk.all_control_frames)
                conn.event_queue.put_nowait(
                    WireErrorEvent(code="quota_exceeded", message="raw secret token=xyz", raw={})
                )
                alert = await spk.wait_for_control("alert", start_index=ended_idx, timeout_s=5.0)
                assert alert["code"] == "quota_exceeded"
                assert "xyz" not in alert["message"]

                ended = await spk.wait_for_control("session_ended", start_index=ended_idx, timeout_s=5.0)
                assert ended["reason"] == "quota_exceeded"
                assert bridge.coordinator.active_room_id is None


# ---------------------------------------------------------------------------
# M1 + M7 + L3: Engine validation, JSON api_key redaction, case-collision handoff
# ---------------------------------------------------------------------------


async def test_engine_rejects_non_gpt_live_negotiation() -> None:
    async with FakeHermesServer(token="tok") as server:
        server.session_extra_fields = {"engine": "paid-realtime"}
        cfg = BridgeConfig(hermes_base_url=server.base_url, hermes_session_token="tok")
        async with HermesClient(cfg) as hermes:
            engine = GptLiveEngine(hermes, cfg)
            with pytest.raises(SubscriptionAuthError, match="unexpected engine"):
                await engine.connect(VoiceSessionContext(room_name="kitchen"))


async def test_diagnostics_redacts_json_api_key_in_error_body() -> None:
    cfg = BridgeConfig(
        hermes_base_url="http://127.0.0.1:1",
        hermes_session_token="h-tok",
        admin_token="a-tok",
    )

    class _LeakyEngine(_ReviewVoiceEngine):
        async def check_preflight(self) -> VoiceLiveStatus:
            raise HermesRpcError('HTTP 500: {"api_key": "sk-secret-value-123", "err": "bad"}')

    hermes = HermesClient(cfg)
    try:
        diag = AdminDiagnosticsService(cfg, hermes, _LeakyEngine())
        res = await diag.check_gpt_live()
        assert res["ok"] is False
        assert "sk-secret-value-123" not in res["summary"]
        assert "[REDACTED]" in res["summary"]
    finally:
        await hermes.close()


async def test_handoff_rejects_ambiguous_case_colliding_rooms() -> None:
    async with FakeHermesServer(token="tok") as server:
        server.oneshot_behavior = lambda _p: {
            "text": '{"action": "handoff", "source_room": "OFFICE", "follow_up_prompt": null}'
        }
        cfg = BridgeConfig(hermes_base_url=server.base_url, hermes_session_token="tok")
        async with HermesClient(cfg) as hermes:
            decision = await classify_room_routing_intent(
                hermes,
                utterance="Continue from office",
                current_room_id="kitchen",
                other_active_rooms=["Office", "office"],
                has_background=False,
                background_expired=False,
            )
            assert decision.action == "none"
