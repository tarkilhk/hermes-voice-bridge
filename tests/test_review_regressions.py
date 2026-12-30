"""Focused regression tests for Milestone 1 independent audit findings."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from unittest.mock import patch

import pytest
from aiohttp import web

from hermes_voice_bridge.config import BridgeConfig
from hermes_voice_bridge.coordinator.resilience import VoiceResiliencePolicy
from hermes_voice_bridge.coordinator.rooms import RoomCoordinator
from hermes_voice_bridge.coordinator.session import VoiceCoordinator
from hermes_voice_bridge.coordinator.utterance import (
    SettledDelegation,
    UtteranceAccumulator,
)
from hermes_voice_bridge.errors import HermesRpcError, VoiceConnectionError
from hermes_voice_bridge.hermes.client import HermesClient
from hermes_voice_bridge.probe import run_probe
from hermes_voice_bridge.app import BridgeServer
from hermes_voice_bridge.voice.engine import (
    DEFAULT_DEVELOPER_PERSONA,
    LiveVoiceConnection,
    VoiceEngine,
    VoiceSessionContext,
)
from hermes_voice_bridge.voice.frameless_bidi import (
    InputTranscriptEvent,
    OutputTranscriptEvent,
    SessionClosedEvent,
    VoiceWireEvent,
)
from tests.harness.fake_hermes import FakeHermesServer, FakeSessionState
from tests.harness.room_client import SimulatedRoomClient


class _StubSink:
    def __init__(self) -> None:
        self.is_closed = False
        self.json_frames: list[dict[str, Any]] = []
        self.audio_chunks: list[bytes] = []

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.json_frames.append(payload)

    async def send_audio(self, pcm_bytes: bytes) -> None:
        self.audio_chunks.append(pcm_bytes)


class _StubVoiceConnection(LiveVoiceConnection):
    def __init__(
        self,
        *,
        session_id: str = "stub_voice",
        close_gate: asyncio.Event | None = None,
        close_started: asyncio.Event | None = None,
        raise_on_send: bool = False,
    ) -> None:
        self._session_id = session_id
        self._close_gate = close_gate
        self._close_started = close_started
        self._raise_on_send = raise_on_send
        self._connected = True
        self._events: asyncio.Queue[VoiceWireEvent] = asyncio.Queue()
        self._audio: asyncio.Queue[bytes] = asyncio.Queue()

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def protocol(self) -> str:
        return "frameless_bidi"

    @property
    def engine_name(self) -> str:
        return "stub-live"

    @property
    def is_connected(self) -> bool:
        return self._connected

    def push_input_audio(self, pcm_bytes: bytes, *, pad_tail: bool = False) -> int:
        return len(pcm_bytes)

    def clear_input_audio(self) -> None:
        return None

    def send_speakable(self, text: str, delegation_id: str | None = None) -> list[dict[str, Any]]:
        if self._raise_on_send:
            raise VoiceConnectionError("oai-events closed mid-send")
        return [{"text": text, "delegation_item_id": delegation_id}]

    def send_commentary(self, text: str, delegation_id: str | None = None) -> list[dict[str, Any]]:
        if self._raise_on_send:
            raise VoiceConnectionError("oai-events closed mid-send")
        return [{"text": text, "delegation_item_id": delegation_id}]

    def pause_input_audio(self) -> None:
        return None

    def resume_input_audio(self) -> None:
        return None

    async def next_event(self, *, timeout_s: float | None = None) -> VoiceWireEvent:
        if timeout_s is None:
            return await self._events.get()
        return await asyncio.wait_for(self._events.get(), timeout=timeout_s)

    async def next_output_audio(self, *, timeout_s: float | None = None) -> bytes:
        if timeout_s is None:
            return await self._audio.get()
        return await asyncio.wait_for(self._audio.get(), timeout=timeout_s)

    async def close(self) -> None:
        if self._close_started is not None:
            self._close_started.set()
        if self._close_gate is not None:
            await self._close_gate.wait()
        self._connected = False


class _SequencedVoiceEngine(VoiceEngine):
    name = "stub-live"

    def __init__(self, connections: list[_StubVoiceConnection]) -> None:
        self._connections = list(connections)

    async def check_preflight(self) -> Any:
        return {}

    async def connect(self, context: VoiceSessionContext | None = None) -> LiveVoiceConnection:
        return self._connections.pop(0)


# ---------------------------------------------------------------------------
# Must-fix 1: Token redaction across config repr, HermesClient, alerts, logs & probe
# ---------------------------------------------------------------------------


async def test_token_redacted_in_config_repr_ws_error_alerts_logs_and_probe(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_token = "SUPER_SECRET_HERMES_TOKEN_98765"

    async with FakeHermesServer(token="server-expected-token") as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token=secret_token,
        )

        # 1. BridgeConfig.__repr__ MUST NOT expose hermes_session_token.
        assert secret_token not in repr(cfg)
        assert secret_token not in str(cfg)

        # 2. HermesClient.connect() on HTTP 401 WS handshake failure MUST NOT leak token or query.
        client = HermesClient(cfg)
        try:
            with pytest.raises(HermesRpcError) as exc_info:
                await client.connect()
            err = exc_info.value
            assert err.code == 401
            assert secret_token not in str(err)
            assert "?token=" not in str(err)
            assert err.__cause__ is None
        finally:
            await client.close()

        # 3. Browser alert frame & server logs MUST NEVER leak token or raw ws URL.
        with caplog.at_level(logging.WARNING, logger="hermes_voice_bridge"):
            async with BridgeServer(cfg, host="127.0.0.1", port=0) as bridge:
                async with SimulatedRoomClient(bridge.base_url, "kitchen") as room_client:
                    await room_client.wake()
                    alert = await room_client.wait_for_control("alert", timeout_s=5.0)
                    assert alert["code"] == "subscription_unavailable"
                    assert secret_token not in alert["message"]
                    assert "?token=" not in alert["message"]
                    assert "ws://" not in alert["message"]
                    await room_client.wait_for_control("session_ended", timeout_s=5.0)

        for record in caplog.records:
            rendered = record.getMessage()
            assert secret_token not in rendered
            assert "?token=" not in rendered

        # 4. Probe failure MUST NOT leak token either.
        with pytest.raises(HermesRpcError) as probe_exc:
            await run_probe(cfg, timeout_s=5.0)
        assert secret_token not in str(probe_exc.value)
        assert "?token=" not in str(probe_exc.value)


# ---------------------------------------------------------------------------
# Must-fix 2: Call-keyed VoiceResiliencePolicy state prevents stale close wipe
# ---------------------------------------------------------------------------


async def test_delayed_old_call_teardown_preserves_new_call_resilience_state() -> None:
    """A delayed on_connection_closed for call 1 MUST NOT wipe call 2's resilience state/timers."""
    close_started = asyncio.Event()
    release_old_close = asyncio.Event()

    conn1 = _StubVoiceConnection(
        session_id="v1",
        close_gate=release_old_close,
        close_started=close_started,
    )
    conn2 = _StubVoiceConnection(session_id="v2")
    engine = _SequencedVoiceEngine([conn1, conn2])

    async with FakeHermesServer(token="race-tok") as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="race-tok",
            silence_timeout_s=0.15,
        )
        policy = VoiceResiliencePolicy(config=cfg, farewell_settle_s=0.05)
        async with HermesClient(cfg) as hermes:
            coord = VoiceCoordinator(cfg, hermes, engine, resilience_policy=policy)
            sink = _StubSink()
            await coord.attach_room("kitchen", sink, device_id="kitchen-dev")

            # Open call 1 and wait for it to reach listening.
            await coord.wake("kitchen")
            for _ in range(100):
                if coord.active_state == "listening":
                    break
                await asyncio.sleep(0.01)
            assert coord.active_state == "listening"
            call1 = coord._active_call
            assert call1 is not None

            # Trigger an unsolicited teardown on call 1 (e.g. remote SessionClosedEvent,
            # outside _wake_lock) that stalls inside voice_conn.close().
            conn1._events.put_nowait(SessionClosedEvent(reason="connection_lost", raw={}))
            await asyncio.wait_for(close_started.wait(), timeout=2.0)

            # While call 1 is still stuck inside voice_conn.close(), wake() opens call 2!
            await coord.wake("kitchen")
            for _ in range(100):
                if coord._active_call is not None and coord._active_call is not call1:
                    if coord.active_state == "listening":
                        break
                await asyncio.sleep(0.01)
            call2 = coord._active_call
            assert call2 is not None and call2.call_id != call1.call_id
            assert coord.active_state == "listening"

            # Now let call 1 finish voice_conn.close() and invoke delayed on_connection_closed!
            release_old_close.set()
            await asyncio.sleep(0.05)

            # Call 2's resilience state MUST still be intact -> playback_done starts silence timer
            # and hangs up call 2 after 0.15s!
            await coord.handle_playback_done("kitchen")
            for _ in range(100):
                if coord.active_room_id is None:
                    break
                await asyncio.sleep(0.02)

            assert coord.active_room_id is None
            reasons = [
                f["reason"] for f in sink.json_frames if f.get("type") == "session_ended"
            ]
            assert "silence_timeout" in reasons
            await coord.close()


# ---------------------------------------------------------------------------
# Must-fix 3: Clear _pending_user_fragments across non-delegated turns
# ---------------------------------------------------------------------------


def test_non_delegated_turns_clear_pending_fragments_and_keep_delegation_prompt_clean() -> None:
    now = [0.0]

    def clock() -> float:
        return now[0]

    acc = UtteranceAccumulator(delegation_settle_s=1.0, clock=clock)

    # Non-delegated greeting turn 1.
    u1 = acc.add_input_fragment("Hey Hermes")
    assert u1 is not None
    acc.add_output_fragment("Hi! How can I help?")
    assert acc.pending_user_text == ""

    # Non-delegated small-talk turn 2.
    u2 = acc.add_input_fragment("Just testing the mic")
    assert u2 is not None
    assert u2.utterance_id != u1.utterance_id
    acc.add_output_fragment("Sounds great, I can hear you clearly.")
    assert acc.pending_user_text == ""

    # Subsequent delegated turn MUST NOT concatenate prior non-delegated user turns.
    u3 = acc.add_input_fragment("Check my calendar for tomorrow")
    assert u3 is not None
    assert u3.utterance_id != u2.utterance_id
    acc.on_delegation_created("del_cal")

    # An assistant filler during the pending delegation settle hold MUST preserve fragments!
    acc.add_output_fragment("Let me look that up.")
    assert acc.pending_user_text == "Check my calendar for tomorrow"

    now[0] += 1.0
    settled = acc.poll_due(room_header="Room: kitchen")
    assert isinstance(settled, SettledDelegation)
    assert settled.prompt == "Check my calendar for tomorrow"
    assert "Hey Hermes" not in settled.prompt
    assert "Just testing the mic" not in settled.prompt

    # Distinct non-delegated turns appear as separate User: lines in voice_context.
    assert "User: Hey Hermes\nAssistant: Hi! How can I help?" in settled.voice_context
    assert "User: Just testing the mic\nAssistant: Sounds great" in settled.voice_context
    assert "User: Check my calendar for tomorrow" in settled.voice_context


# ---------------------------------------------------------------------------
# Must-fix 4a: Unexpected DataChannel close unblocks cleanly with connection_lost
# ---------------------------------------------------------------------------


async def test_unexpected_datachannel_close_unblocks_and_tears_down_call() -> None:
    """Closing remote oai-events DataChannel without session.closed must unblock and clean up."""
    async with FakeHermesServer(token="dc-tok", auto_trigger_delegation=False) as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="dc-tok")
        async with BridgeServer(cfg, host="127.0.0.1", port=0) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen") as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None and peer._channel is not None

                # Abruptly close the remote DataChannel WITHOUT sending a session.closed frame.
                peer._channel.close()

                ended = await client.wait_for_control("session_ended", timeout_s=5.0)
                assert ended["reason"] == "connection_lost"
                await client.wait_for_state("idle", timeout_s=5.0)
                assert bridge.coordinator.active_room_id is None


# ---------------------------------------------------------------------------
# Must-fix 4b: Unexpected Hermes WS disconnect mid-delegation unblocks cleanly
# ---------------------------------------------------------------------------


async def test_hermes_ws_disconnect_mid_delegation_unblocks_and_emits_safe_alert() -> None:
    """Dropping Hermes /api/ws mid-delegation must unblock _run_hermes_delegation with safe alert."""
    secret_token = "DROP_WS_SECRET_TOKEN_111"

    async def drop_ws_prompt(
        server: FakeHermesServer,
        ws: web.WebSocketResponse,
        state: FakeSessionState,
        prompt_record: dict[str, Any],
    ) -> None:
        await server.send_ws_notification(
            ws, "status.update", {"session_id": state.session_id, "status": "working"}
        )
        await asyncio.sleep(0.05)
        await ws.close()

    async with FakeHermesServer(token=secret_token, auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.prompt_behavior = drop_ws_prompt
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token=secret_token,
        )
        policy = VoiceResiliencePolicy(config=cfg, first_progress_s=10.0)
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            resilience_policy=policy,
            delegation_settle_s=0.04,
            delegation_hold_max_s=0.2,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen") as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None

                peer.emit_transcript_and_delegation(
                    ["Run a long report"], delegation_id="del_drop"
                )

                alert = await client.wait_for_control("alert", timeout_s=5.0)
                assert alert["code"] == "voice_error"
                assert secret_token not in alert["message"]
                assert "?token=" not in alert["message"]

                # Active delegation MUST be cleared and state returned to listening (not hung).
                await client.wait_for_state("listening", start_index=len(client.all_control_frames) - 2, timeout_s=5.0)
                call = bridge.coordinator._active_call
                assert call is not None
                assert call.active_delegation_id is None


# ---------------------------------------------------------------------------
# Must-fix 5: Approval fail-closed allow-list rejects unrecognized choice labels
# ---------------------------------------------------------------------------


async def test_unknown_approval_choice_fails_closed_never_approves() -> None:
    """Unrecognized approval choice labels (e.g. 'decline', 'custom_option') MUST fail closed."""
    approval_sent = asyncio.Event()

    async def custom_choice_approval_prompt(
        server: FakeHermesServer,
        ws: web.WebSocketResponse,
        state: FakeSessionState,
        prompt_record: dict[str, Any],
    ) -> None:
        sid = state.session_id
        approval_sent.set()
        decision = await server.send_server_request(
            ws,
            "approval",
            {
                "session_id": sid,
                "request_id": "apr_custom_1",
                "prompt": "Delete production backups?",
                "choices": ["once", "decline", "custom_option"],
            },
        )
        reply = f"Result approved={decision.get('approved')} reason={decision.get('reason')}"
        await server.send_ws_notification(ws, "message.complete", {"session_id": sid, "text": reply})

    def oneshot_returns_unrecognized_then_once(params: dict[str, Any]) -> dict[str, Any]:
        prompt = str(params.get("input") or params.get("prompt") or "").lower()
        if "first try" in prompt:
            return {"text": json.dumps({"decision": "decline"})}
        if "second try" in prompt:
            return {"text": json.dumps({"decision": "custom_option"})}
        if "yes approve once" in prompt:
            return {"text": json.dumps({"decision": "once"})}
        return {"text": json.dumps({"decision": "ambiguous"})}

    async with FakeHermesServer(token="allow-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.prompt_behavior = custom_choice_approval_prompt
        hermes_srv.oneshot_behavior = oneshot_returns_unrecognized_then_once
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="allow-tok",
            silence_timeout_s=10.0,
        )
        policy = VoiceResiliencePolicy(config=cfg, farewell_settle_s=0.05)
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            resilience_policy=policy,
            delegation_settle_s=0.04,
            delegation_hold_max_s=0.2,
            aside_settle_s=0.05,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen") as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None

                peer.emit_transcript_and_delegation(
                    ["Delete production backups"], delegation_id="del_bak"
                )
                await asyncio.wait_for(approval_sent.wait(), timeout=5.0)
                await client.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "approval" in f.get("text", "").lower(),
                    timeout_s=5.0,
                )
                await client.playback_done()

                # 1. Unrecognized negative label 'decline' -> fails closed (NEVER approved=True).
                idx1 = len(client.all_control_frames)
                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "u_apr_1", "text": "First try"},
                        "start_ms": 100,
                        "end_ms": 200,
                    }
                )
                await client.wait_for_control(
                    "transcript",
                    start_index=idx1,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "clear decision" in f.get("text", "").lower(),
                    timeout_s=5.0,
                )
                assert hermes_srv.approval_responses == []
                assert policy.has_pending_server_request() is True
                await client.playback_done()

                # 2. Unrecognized arbitrary label 'custom_option' -> fails closed (NEVER approved=True).
                idx2 = len(client.all_control_frames)
                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "u_apr_2", "text": "Second try"},
                        "start_ms": 300,
                        "end_ms": 400,
                    }
                )
                await client.wait_for_control(
                    "transcript",
                    start_index=idx2,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "clear decision" in f.get("text", "").lower(),
                    timeout_s=5.0,
                )
                assert hermes_srv.approval_responses == []
                assert policy.has_pending_server_request() is True
                await client.playback_done()

                # 3. Allow-listed 'once' -> approved cleanly.
                idx3 = len(client.all_control_frames)
                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "u_apr_3", "text": "Yes approve once"},
                        "start_ms": 500,
                        "end_ms": 600,
                    }
                )
                await client.wait_for_control(
                    "transcript",
                    start_index=idx3,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "approved=True" in f.get("text", ""),
                    timeout_s=5.0,
                )
                assert len(hermes_srv.approval_responses) == 1
                assert hermes_srv.approval_responses[0]["approved"] is True
                assert hermes_srv.approval_responses[0]["reason"] == "once"


# ---------------------------------------------------------------------------
# Should-fix 9: Barge-in during Voice progress update does NOT call session.interrupt
# ---------------------------------------------------------------------------


async def test_barge_in_during_progress_update_does_not_interrupt_and_steers_via_aside() -> None:
    """Speaking over a Voice progress update flushes playback & steers via aside without session.interrupt."""
    release_answer = asyncio.Event()

    async def slow_tool_prompt(
        server: FakeHermesServer,
        ws: web.WebSocketResponse,
        state: FakeSessionState,
        prompt_record: dict[str, Any],
    ) -> None:
        sid = state.session_id
        await server.send_ws_notification(
            ws,
            "tool.start",
            {"session_id": sid, "tool": "flight_search", "summary": "searching flights"},
        )
        await release_answer.wait()
        await server.send_ws_notification(
            ws,
            "message.complete",
            {"session_id": sid, "text": "Found three Europe flights for next week."},
        )

    async with FakeHermesServer(token="prog-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.prompt_behavior = slow_tool_prompt
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="prog-tok",
            silence_timeout_s=10.0,
        )
        policy = VoiceResiliencePolicy(
            config=cfg,
            first_progress_s=0.1,
            progress_interval_s=0.25,
            user_active_s=0.05,
            quiet_after_mouth_s=0.05,
            quiet_after_user_s=0.05,
            progress_poll_interval_s=0.02,
        )
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            resilience_policy=policy,
            delegation_settle_s=0.04,
            delegation_hold_max_s=0.2,
            aside_settle_s=0.06,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen") as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None

                peer.emit_transcript_and_delegation(
                    ["Search flights for next week"], delegation_id="del_flights"
                )

                # Wait for Voice progress commentary frame to be sent to GPT-Live, then simulate
                # GPT-Live voicing that brief progress update (Hermes has NOT streamed its answer).
                for _ in range(100):
                    if any(
                        ev.get("channel") == "commentary"
                        and ev.get("delegation_item_id") == "del_flights"
                        for ev in peer.received_events
                    ):
                        break
                    await asyncio.sleep(0.02)
                assert any(
                    ev.get("channel") == "commentary"
                    and ev.get("delegation_item_id") == "del_flights"
                    for ev in peer.received_events
                )
                peer.push_output_audio_tone(duration_ms=300)
                peer.send_wire_event(
                    {
                        "type": "output_transcript.added",
                        "item": {"id": "out_prog", "text": "Still searching flights for you."},
                        "start_ms": 200,
                        "end_ms": 450,
                    }
                )
                await client.wait_for_state("speaking", timeout_s=5.0)
                call = bridge.coordinator._active_call
                assert call is not None
                assert call.active_delegation_id == "del_flights"
                assert call.assistant_streaming_started is False

                # User speaks over the progress update -> flushes playback, switches to listening,
                # does NOT call session.interrupt, and steers Hermes via session.steer!
                idx_before_speak = len(client.all_control_frames)
                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "in_steer", "text": "Actually focus on Europe only"},
                        "start_ms": 500,
                        "end_ms": 900,
                    }
                )
                await client.wait_for_control(
                    "playback_flush", start_index=idx_before_speak, timeout_s=5.0
                )
                await client.wait_for_state(
                    "listening", start_index=idx_before_speak, timeout_s=5.0
                )

                # Wait for aside to settle and send session.steer.
                for _ in range(100):
                    if any(name == "session.steer" for name, _ in hermes_srv.control_calls):
                        break
                    await asyncio.sleep(0.02)

                control_names = [name for name, _ in hermes_srv.control_calls]
                assert "session.interrupt" not in control_names
                assert "session.steer" in control_names
                steer_params = [
                    p for name, p in hermes_srv.control_calls if name == "session.steer"
                ]
                assert "Europe only" in steer_params[0]["text"]

                # Release Hermes final answer and verify it still completes and speaks!
                idx_before_ans = len(client.all_control_frames)
                release_answer.set()
                await client.wait_for_control(
                    "transcript",
                    start_index=idx_before_ans,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Europe flights" in f.get("text", ""),
                    timeout_s=5.0,
                )


# ---------------------------------------------------------------------------
# Should-fix 6, 7 & 9 additional checks
# ---------------------------------------------------------------------------


async def test_fast_failing_prompt_submit_does_not_transition_to_thinking() -> None:
    """Fast-failing prompt.submit must emit safe alert and NOT leave state in 'thinking'."""
    async with FakeHermesServer(token="fail-tok", auto_trigger_delegation=False) as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="fail-tok")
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

                idx_before = len(client.all_control_frames)
                with patch.object(
                    bridge.coordinator.hermes,
                    "prompt_submit",
                    side_effect=HermesRpcError("internal failure with ?token=fail-tok", code=500),
                ):
                    peer.emit_transcript_and_delegation(["Trigger error"], delegation_id="del_err")
                    alert = await client.wait_for_control("alert", start_index=idx_before, timeout_s=5.0)
                    assert alert["code"] == "voice_error"
                    assert "fail-tok" not in alert["message"]
                    await asyncio.sleep(0.05)

                states_after = [
                    f["state"]
                    for f in client.all_control_frames[idx_before:]
                    if f.get("type") == "state"
                ]
                assert "thinking" not in states_after
                assert bridge.coordinator.active_state == "listening"


async def test_pending_delegation_suppresses_farewell_and_speech_during_farewell_blocks_silence() -> None:
    """Verify Should-fix 7: no farewell oneshot during delegation hold & speech cancels silence timer."""
    farewell_started = asyncio.Event()
    release_farewell = asyncio.Event()

    class _FakeHermes:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def llm_oneshot(self, prompt: str, **_: Any) -> dict[str, Any]:
            self.calls.append(prompt)
            farewell_started.set()
            await release_farewell.wait()
            return {"text": json.dumps({"farewell": False})}

    class _FakeCtrl:
        def __init__(self, hermes: _FakeHermes) -> None:
            self.call_id = 1
            self.room_id = "kitchen"
            self.device_id = "kitchen-1"
            self.hermes_session_id = "sess_1"
            self.active_delegation_id: str | None = None
            self.has_pending_delegation = False
            self.execution_generation: int | None = None
            self.speech_generation = 0
            self.state = "listening"
            self.hermes = hermes
            self.hangups: list[str] = []

        def send_speakable(self, text: str, **_: Any) -> bool:
            return True

        def send_commentary(self, text: str, **_: Any) -> bool:
            return True

        async def emit_alert(self, code: str, message: str) -> None:
            return None

        async def emit_state(self, state: str) -> None:
            self.state = state

        async def flush_playback(self) -> None:
            return None

        async def hangup(self, reason: str = "policy_hangup") -> None:
            self.hangups.append(reason)

        async def switch_hermes_session(self, handle: Any) -> None:
            return None

    fake_hermes = _FakeHermes()
    ctrl = _FakeCtrl(fake_hermes)
    policy = VoiceResiliencePolicy(silence_timeout_s=0.12, farewell_settle_s=0.5)
    await policy.on_connection_opened(ctrl)  # type: ignore[arg-type]

    # 1. While has_pending_delegation is True, assistant speech MUST NOT fire farewell oneshot.
    await policy.on_user_speech(
        ctrl,  # type: ignore[arg-type]
        InputTranscriptEvent(text="Check weather", start_ms=0, end_ms=100, item_id="i1", raw={}),
    )
    ctrl.has_pending_delegation = True
    await policy.on_assistant_speech(
        ctrl,  # type: ignore[arg-type]
        OutputTranscriptEvent(text="Sure, checking.", start_ms=110, end_ms=200, item_id="o1", raw={}),
    )
    await asyncio.sleep(0.05)
    assert fake_hermes.calls == []

    # 2. If user speaks while on_playback_done awaits farewell_check_task, silence timer MUST NOT start.
    ctrl.has_pending_delegation = False
    await policy.on_user_speech(
        ctrl,  # type: ignore[arg-type]
        InputTranscriptEvent(text="Thanks", start_ms=300, end_ms=400, item_id="i2", raw={}),
    )
    await policy.on_assistant_speech(
        ctrl,  # type: ignore[arg-type]
        OutputTranscriptEvent(text="You're welcome!", start_ms=410, end_ms=500, item_id="o2", raw={}),
    )
    await asyncio.wait_for(farewell_started.wait(), timeout=2.0)

    playback_task = asyncio.create_task(policy.on_playback_done(ctrl))  # type: ignore[arg-type]
    await asyncio.sleep(0.02)
    # User starts speaking while on_playback_done is awaiting farewell_check_task!
    await policy.on_user_speech(
        ctrl,  # type: ignore[arg-type]
        InputTranscriptEvent(text="Actually one more thing", start_ms=600, end_ms=700, item_id="i3", raw={}),
    )
    release_farewell.set()
    await playback_task

    # Wait longer than silence_timeout_s (0.12s): hangup MUST NOT have fired!
    await asyncio.sleep(0.2)
    assert ctrl.hangups == []
    await policy.on_connection_closed(ctrl, "test_done")  # type: ignore[arg-type]


async def test_handoff_confirmation_carries_delegation_id_and_voice_send_catches_error() -> None:
    """Verify Should-fix 6 (persona + delegation_item_id on handoff confirm) & Should-fix 9 (_send_voice_text)."""
    assert "another room" in DEFAULT_DEVELOPER_PERSONA.lower()
    assert "previous conversation" in DEFAULT_DEVELOPER_PERSONA.lower()

    # 1. Verify _send_voice_text catches VoiceConnectionError and returns False cleanly.
    broken_conn = _StubVoiceConnection(session_id="v_broken", raise_on_send=True)
    engine = _SequencedVoiceEngine([broken_conn])
    async with FakeHermesServer(token="ho-tok", auto_trigger_delegation=False) as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="ho-tok")
        async with HermesClient(cfg) as hermes:
            coord = VoiceCoordinator(cfg, hermes, engine)
            sink = _StubSink()
            await coord.attach_room("kitchen", sink)
            await coord.wake("kitchen")
            for _ in range(100):
                if coord.active_state == "listening":
                    break
                await asyncio.sleep(0.01)
            call = coord._active_call
            assert call is not None
            assert coord._send_voice_text(call, "progress note", channel="commentary") is False
            await coord.close()

    # 2. Verify handoff confirmation carries delegation_item_id == settled.delegation_id.
    def route_handoff_only(params: dict[str, Any]) -> dict[str, Any]:
        prompt = str(params.get("input") or params.get("prompt") or "").lower()
        if "bring the kitchen" in prompt:
            return {
                "text": json.dumps(
                    {"action": "handoff", "source_room": "kitchen", "follow_up_prompt": None}
                )
            }
        return {"text": json.dumps({"action": "none", "source_room": None, "follow_up_prompt": None})}

    async with FakeHermesServer(token="ho2-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.oneshot_behavior = route_handoff_only
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="ho2-tok")
        rooms = RoomCoordinator(inactivity_timeout_s=1800.0)
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            room_provider=rooms,
            delegation_settle_s=0.04,
            delegation_hold_max_s=0.2,
        ) as bridge:
            async with (
                SimulatedRoomClient(bridge.base_url, "kitchen") as kitchen,
                SimulatedRoomClient(bridge.base_url, "office") as office,
            ):
                await kitchen.wake()
                await kitchen.wait_for_state("listening")
                peer_k = hermes_srv.last_peer
                assert peer_k is not None
                peer_k.emit_transcript_and_delegation(["Kitchen turn"], delegation_id="del_k1")
                await kitchen.wait_for_control("transcript", predicate=lambda f: f.get("speaker") == "assistant")
                await kitchen.hangup()
                await kitchen.wait_for_control("session_ended")

                await office.wake()
                await office.wait_for_state("listening")
                peer_o = hermes_srv.last_peer
                assert peer_o is not None
                peer_o.emit_transcript_and_delegation(
                    ["Bring the kitchen discussion here"], delegation_id="del_ho_confirm"
                )
                await office.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "moved the kitchen" in f.get("text", "").lower(),
                    timeout_s=5.0,
                )

                # Confirm the speakable handoff confirmation frame used delegation.context.append
                # with delegation_item_id == "del_ho_confirm"!
                parsed_frames = [json.loads(raw) for raw in peer_o.received_raw_frames]
                confirm_frames = [
                    f
                    for f in parsed_frames
                    if f.get("type") == "delegation.context.append"
                    and f.get("delegation_item_id") == "del_ho_confirm"
                    and f.get("channel") == "speakable"
                    and "moved the kitchen"
                    in "".join(
                        item.get("text", "")
                        for item in (f.get("content") or [])
                        if isinstance(item, dict)
                    ).lower()
                ]
                assert len(confirm_frames) >= 1


async def test_downlink_audio_silence_gate_drops_idle_zero_frames_keeps_speech_and_hangover() -> None:
    """Real WebRTC tracks emit continuous all-zero PCM16 frames while idle; gate them cleanly."""
    from hermes_voice_bridge.voice.audio import generate_pcm16_tone

    frame_bytes = 960  # 20 ms at 24 kHz mono s16le

    async with FakeHermesServer(token="gate-tok", auto_trigger_delegation=False) as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="gate-tok")
        async with BridgeServer(cfg, host="127.0.0.1", port=0) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen") as client:
                await client.wake()
                await client.wait_for_state("listening")
                call = bridge.coordinator._active_call
                assert call is not None and call.voice_conn is not None
                out_q = call.voice_conn._output_audio_queue  # type: ignore[attr-defined]

                # Push 25 pure-zero idle frames -> none should be forwarded to the room sink.
                zero_frame = b"\x00" * frame_bytes
                for _ in range(25):
                    out_q.put_nowait(zero_frame)
                await asyncio.sleep(0.15)
                assert client.total_received_audio_bytes == 0

                # Push 2 non-silent frames followed by 30 zero frames -> 2 speech + 20 hangover = 22 frames.
                tone_frame = generate_pcm16_tone(duration_ms=20, frequency_hz=440.0, amplitude=0.25)
                out_q.put_nowait(tone_frame)
                out_q.put_nowait(tone_frame)
                for _ in range(30):
                    out_q.put_nowait(zero_frame)
                await asyncio.sleep(0.25)
                assert client.total_received_audio_bytes == 22 * frame_bytes

                # A natural 300 ms intra-sentence pause (15 silent frames < 20 hangover)
                # must pass through continuously without chopping the stream, followed by
                # 20 hangover frames after the trailing speech frame (1 + 15 + 1 + 20 = 37).
                before_pause = client.total_received_audio_bytes
                out_q.put_nowait(tone_frame)
                for _ in range(15):
                    out_q.put_nowait(zero_frame)
                out_q.put_nowait(tone_frame)
                for _ in range(30):
                    out_q.put_nowait(zero_frame)
                await asyncio.sleep(0.25)
                assert client.total_received_audio_bytes - before_pause == 37 * frame_bytes

                await client.hangup()
                await client.wait_for_control("session_ended")


async def test_trailing_punctuation_input_token_never_triggers_barge_in_or_cancels_farewell() -> None:
    """A lone trailing punctuation token ('.', '?') arriving right after Voice starts speaking
    must neither emit playback_flush nor cancel an in-flight farewell hangup.
    """
    from hermes_voice_bridge.coordinator.resilience import VoiceResiliencePolicy

    def farewell_oneshot(params: dict[str, Any]) -> dict[str, Any]:
        prompt = str(params.get("input") or params.get("prompt") or "").lower()
        return {"text": json.dumps({"farewell": "all set for the evening" in prompt})}

    async with FakeHermesServer(token="punct-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.oneshot_behavior = farewell_oneshot
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="punct-tok",
            silence_timeout_s=15.0,
        )
        policy = VoiceResiliencePolicy(
            config=cfg,
            farewell_settle_s=0.1,
            farewell_fallback_hangup_s=3.0,
        )
        async with BridgeServer(cfg, host="127.0.0.1", port=0, resilience_policy=policy) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen") as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None

                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "u1", "text": "We are all set for the evening"},
                        "start_ms": 0,
                        "end_ms": 400,
                    }
                )
                peer.send_wire_event(
                    {
                        "type": "output_transcript.added",
                        "item": {"id": "a1", "text": "You're"},
                        "start_ms": 420,
                        "end_ms": 500,
                    }
                )
                await client.wait_for_state("speaking")

                # Trailing lone "." arrives right after Voice begins speaking.
                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "u2", "text": "."},
                        "start_ms": 510,
                        "end_ms": 520,
                    }
                )
                peer.send_wire_event(
                    {
                        "type": "output_transcript.added",
                        "item": {"id": "a2", "text": " welcome, goodbye!"},
                        "start_ms": 530,
                        "end_ms": 900,
                    }
                )
                await asyncio.sleep(0.15)
                assert [f for f in client.all_control_frames if f.get("type") == "playback_flush"] == []

                await client.playback_done()
                ended = await client.wait_for_control("session_ended", timeout_s=3.0)
                assert ended["reason"] == "user_farewell"


async def test_delegated_hangup_phrase_intercepted_without_hermes_and_ends_call() -> None:
    """When GPT-Live erroneously delegates 'hang up' / 'stop listening' / 'goodbye' to Hermes,
    the bridge MUST intercept it, never submit it to Hermes, say Goodbye, and end the call."""
    from hermes_voice_bridge.coordinator.resilience import VoiceResiliencePolicy

    async with FakeHermesServer(token="hup-tok", auto_trigger_delegation=False) as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="hup-tok",
            silence_timeout_s=5.0,
        )
        policy = VoiceResiliencePolicy(
            config=cfg,
            farewell_settle_s=0.05,
            farewell_fallback_hangup_s=0.25,
        )
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            resilience_policy=policy,
            delegation_settle_s=0.04,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "office") as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None

                # GPT-Live emits a delegation.created for "Hey Alfred, hang up please."
                peer.emit_transcript_and_delegation(
                    ["Hey Alfred, hang up please."],
                    delegation_id="del_hup",
                )
                ended = await client.wait_for_control("session_ended", timeout_s=3.0)
                assert ended["reason"] == "user_farewell"
                assert client.current_state == "idle"
                # Hermes was NEVER asked to hang up!
                assert hermes_srv.submitted_prompts == []


async def test_initial_wake_without_speech_auto_hangs_up_on_silence() -> None:
    """Waking a speaker with zero speech MUST still auto-hang up after silence_timeout_s."""
    from hermes_voice_bridge.coordinator.resilience import VoiceResiliencePolicy

    async with FakeHermesServer(token="init-sil-tok", auto_trigger_delegation=False) as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="init-sil-tok",
            silence_timeout_s=0.25,
        )
        policy = VoiceResiliencePolicy(config=cfg)
        async with BridgeServer(cfg, host="127.0.0.1", port=0, resilience_policy=policy) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "office") as client:
                await client.wake()
                await client.wait_for_state("listening")
                ended = await client.wait_for_control("session_ended", timeout_s=2.0)
                assert ended["reason"] == "silence_timeout"
                assert client.current_state == "idle"


async def test_admin_hangup_endpoint_ends_active_call() -> None:
    """POST /api/admin/devices/{device_id}/hangup immediately ends an active call."""
    import aiohttp

    async with FakeHermesServer(token="adm-hup-tok", auto_trigger_delegation=False) as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="adm-hup-tok",
            admin_token="adm-secret",
            silence_timeout_s=30.0,
        )
        async with BridgeServer(cfg, host="127.0.0.1", port=0) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "office", device_id="vpe-office") as client:
                await client.wake()
                await client.wait_for_state("listening")
                async with aiohttp.ClientSession() as http:
                    async with http.post(
                        f"{bridge.base_url}/api/admin/devices/vpe-office/hangup",
                        headers={"Authorization": "Bearer adm-secret"},
                        json={},
                    ) as resp:
                        assert resp.status == 200
                ended = await client.wait_for_control("session_ended", timeout_s=2.0)
                assert ended["reason"] == "admin_hangup"
                assert client.current_state == "idle"


async def test_bridge_server_persists_room_sessions_across_restart(tmp_path: Any) -> None:
    """BridgeServer with bridge_state_path MUST persist rooms.json and resume the same Hermes
    session after a full server restart instead of starting a new conversation."""
    state_path = tmp_path / "state.json"
    async with FakeHermesServer(token="persist-tok", auto_trigger_delegation=False) as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="persist-tok",
            bridge_state_path=str(state_path),
            room_inactivity_timeout_s=1800.0,
        )
        # First BridgeServer instance creates a Living Room conversation.
        async with BridgeServer(cfg, host="127.0.0.1", port=0, delegation_settle_s=0.04) as bridge1:
            async with SimulatedRoomClient(bridge1.base_url, "Living Room") as client1:
                await client1.wake()
                await client1.wait_for_state("listening")
                peer1 = hermes_srv.last_peer
                assert peer1 is not None
                peer1.emit_transcript_and_delegation(["Count my wine bottles"], delegation_id="del_1")
                await client1.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant",
                    timeout_s=5.0,
                )
                await client1.hangup()
                await client1.wait_for_control("session_ended", timeout_s=3.0)

        assert (tmp_path / "rooms.json").is_file()

        # Brand-new BridgeServer instance (simulating HAOS add-on restart) MUST resume it!
        async with BridgeServer(cfg, host="127.0.0.1", port=0, delegation_settle_s=0.04) as bridge2:
            async with SimulatedRoomClient(bridge2.base_url, "Living Room") as client2:
                await client2.wake()
                await client2.wait_for_state("listening")
                peer2 = hermes_srv.last_peer
                assert peer2 is not None
                peer2.emit_transcript_and_delegation(["Which bottle is best?"], delegation_id="del_2")
                await client2.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant",
                    timeout_s=5.0,
                )
                await client2.hangup()
                await client2.wait_for_control("session_ended", timeout_s=3.0)

        create_calls = [p for m, p in hermes_srv.ws_rpc_calls if m == "session.create"]
        resume_calls = [p for m, p in hermes_srv.ws_rpc_calls if m == "session.resume"]
        assert len(create_calls) == 1
        assert len(resume_calls) == 1
        assert len(hermes_srv.submitted_prompts) == 2
        assert (
            hermes_srv.submitted_prompts[0]["session_id"]
            == hermes_srv.submitted_prompts[1]["session_id"]
        )


async def test_room_coordinator_retries_resume_after_ws_drop_and_tracks_stored_session_id(
    tmp_path: Any,
) -> None:
    """Transient WS disconnect on session.resume reconnects and retries before ever creating
    a new session, and update_stored_session_id persists durable IDs emitted post-create."""
    rooms_file = tmp_path / "rooms.json"
    rooms = RoomCoordinator(inactivity_timeout_s=1800.0, state_path=rooms_file)

    async with FakeHermesServer(token="res-tok", auto_trigger_delegation=False) as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="res-tok")
        async with HermesClient(cfg) as hermes:
            h1 = await rooms.resolve_session(hermes, "Living Room", device_id="vpe-lr")
            assert h1.resumed is False
            # Simulate Hermes WS dropping right before the next wake's session_resume.
            await hermes._close_ws()
            assert not hermes.is_ws_connected

            h2 = await rooms.resolve_session(hermes, "Living Room", device_id="vpe-lr")
            assert h2.resumed is True
            assert h2.stored_session_id == h1.stored_session_id

            # Promoting stored_session_id updates in-memory and on-disk state.
            rooms.update_stored_session_id("Living Room", h2.hermes_session_id, "durable-sid-999")
            reloaded = RoomCoordinator(inactivity_timeout_s=1800.0, state_path=rooms_file)
            st = reloaded.get_room_state("Living Room")
            assert st is not None
            assert st.active_session_id == "durable-sid-999"

        create_calls = [p for m, p in hermes_srv.ws_rpc_calls if m == "session.create"]
        assert len(create_calls) == 1


async def test_updating_developer_persona_does_not_drop_hermes_ws() -> None:
    """Editing Voice instructions alone must NOT tear down the live Hermes gateway WebSocket."""
    async with FakeHermesServer(token="pers-tok", auto_trigger_delegation=False) as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="pers-tok")
        async with BridgeServer(cfg, host="127.0.0.1", port=0) as bridge:
            await bridge.hermes.connect()
            assert bridge.hermes.is_ws_connected
            ws_before = bridge.hermes._ws

            await bridge.coordinator.update_hermes_settings(
                developer_persona="Speak concisely like Alfred."
            )
            assert bridge.hermes.is_ws_connected
            assert bridge.hermes._ws is ws_before




