"""Unit, contract, and end-to-end tests for Ticket 5:
Two-room coordination, natural-language Handoff, Background conversation return,
and strict late-reply / late-approval isolation.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from hermes_voice_bridge.app import BridgeServer
from hermes_voice_bridge.config import BridgeConfig
from hermes_voice_bridge.coordinator.handoff import (
    HandoffDecision,
    classify_room_routing_intent,
)
from hermes_voice_bridge.coordinator.resilience import VoiceResiliencePolicy
from hermes_voice_bridge.coordinator.rooms import RoomCoordinator
from hermes_voice_bridge.hermes.client import HermesClient
from tests.harness.fake_hermes import FakeHermesServer, FakeSessionState
from tests.harness.room_client import SimulatedRoomClient


class FakeClock:
    """Deterministic injectable clock for testing independent Room & Background timers."""

    def __init__(self, start: float = 10_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class _TwoRoomFakeHermesServer(FakeHermesServer):
    """FakeHermesServer with per-session transcripts and profile Long-term memory."""

    def __init__(
        self,
        *,
        token: str = "test-session-token",
        distinct_runtime_ids: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(token=token, **kwargs)
        self.distinct_runtime_ids = distinct_runtime_ids
        self.session_messages: dict[str, list[dict[str, Any]]] = {}
        self.long_term_memory: list[str] = ["User likes espresso in the morning."]
        self._runtime_to_stored: dict[str, str] = {}

    def _resolve_state(self, sid: str) -> FakeSessionState | None:
        if sid in self.sessions:
            return self.sessions[sid]
        stored = self._runtime_to_stored.get(sid)
        if stored is not None:
            return self.sessions.get(stored)
        return None

    async def _handle_rpc(
        self,
        ws: web.WebSocketResponse,
        method: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        if method == "session.create":
            stored_id = f"hermes_stored_{uuid.uuid4().hex[:8]}"
            runtime_id = (
                f"hermes_rt_{uuid.uuid4().hex[:8]}" if self.distinct_runtime_ids else stored_id
            )
            state = FakeSessionState(
                session_id=runtime_id,
                stored_session_id=stored_id,
                profile=params.get("profile"),
                metadata=dict(params.get("metadata") or {}),
            )
            self.sessions[stored_id] = state
            self.session_messages[stored_id] = []
            self._runtime_to_stored[runtime_id] = stored_id
            return {
                "session_id": runtime_id,
                "stored_session_id": stored_id,
                "created": True,
                "execution_generation": state.execution_generation,
            }

        if method == "session.resume":
            stored_id = str(params.get("session_id") or params.get("stored_session_id") or "")
            state = self.sessions.get(stored_id)
            if state is None:
                raise ValueError(f"Unknown stored_session_id: {stored_id}")
            state.detached = False
            if self.distinct_runtime_ids:
                runtime_id = f"hermes_rt_{uuid.uuid4().hex[:8]}"
                state.session_id = runtime_id
                self._runtime_to_stored[runtime_id] = stored_id
            return {
                "session_id": state.session_id,
                "stored_session_id": state.stored_session_id,
                "resumed": True,
                "execution_generation": state.execution_generation,
                "messages": list(self.session_messages.get(stored_id, [])),
            }

        if method == "session.detach":
            sid = str(params.get("session_id", ""))
            state = self._resolve_state(sid)
            if state is None:
                raise ValueError(f"Unknown session_id: {sid}")
            state.detached = True
            return {"session_id": sid, "detached": True}

        if method == "prompt.submit":
            sid = str(params.get("session_id", ""))
            state = self._resolve_state(sid)
            if state is None:
                raise ValueError(f"Unknown session_id: {sid}")
            state.execution_generation += 1
            record = dict(
                params,
                stored_session_id=state.stored_session_id,
                execution_generation=state.execution_generation,
            )
            state.prompts.append(record)
            self.submitted_prompts.append(record)

            task = asyncio.create_task(self._run_prompt_turn(ws, state, record))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            return {
                "accepted": True,
                "session_id": state.session_id,
                "stored_session_id": state.stored_session_id,
                "execution_generation": state.execution_generation,
            }

        return await super()._handle_rpc(ws, method, params)

    async def _run_prompt_turn(
        self,
        ws: web.WebSocketResponse,
        state: FakeSessionState,
        prompt_record: dict[str, Any],
    ) -> None:
        if self.prompt_behavior is not None:
            await self.prompt_behavior(self, ws, state, prompt_record)
            return

        sid = state.session_id
        stored_id = state.stored_session_id
        prompt_text = str(prompt_record.get("text", "")).strip()
        reply = self.default_reply_template.format(prompt=prompt_text)

        self.session_messages.setdefault(stored_id, []).append(
            {"role": "user", "content": prompt_text}
        )
        self.session_messages[stored_id].append({"role": "assistant", "content": reply})

        await self.send_ws_notification(ws, "status.update", {"session_id": sid, "status": "thinking"})
        await self.send_ws_notification(ws, "message.start", {"session_id": sid})
        await self.send_ws_notification(ws, "message.delta", {"session_id": sid, "delta": reply})
        await self.send_ws_notification(ws, "message.complete", {"session_id": sid, "text": reply})


# ---------------------------------------------------------------------------
# Unit & contract tests: RoomCoordinator Handoff & Background return
# ---------------------------------------------------------------------------


async def test_room_coordinator_handoff_moves_not_copies_and_parks_dest_background(
    tmp_path: Path,
) -> None:
    clock = FakeClock(start=1_000.0)
    state_file = tmp_path / "rooms_state.json"
    rooms = RoomCoordinator(inactivity_timeout_s=1800.0, clock=clock, state_path=state_file)

    async with _TwoRoomFakeHermesServer(token="tok", distinct_runtime_ids=True) as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        async with HermesClient(cfg) as hermes:
            hk = await rooms.resolve_session(hermes, "kitchen", device_id="kitchen-sim")
            assert hk.stored_session_id is not None
            hermes_srv.session_messages[hk.stored_session_id].extend(
                [
                    {"role": "user", "content": "How long should I proof sourdough?"},
                    {"role": "assistant", "content": "About four hours at room temperature."},
                ]
            )

            clock.advance(50.0)  # t = 1050
            ho = await rooms.resolve_session(hermes, "office", device_id="office-sim")
            assert ho.stored_session_id is not None
            assert ho.stored_session_id != hk.stored_session_id

            clock.advance(100.0)  # t = 1150
            moved = await rooms.handoff(
                hermes,
                source_room_id="kitchen",
                dest_room_id="office",
                dest_device_id="office-sim",
            )
            assert moved is not None
            assert moved.room_id == "office"
            assert moved.device_id == "office-sim"
            assert moved.resumed is True
            assert moved.stored_session_id == hk.stored_session_id
            assert len(moved.voice_history) == 2
            assert moved.voice_history[0]["content"][0]["text"] == "How long should I proof sourdough?"

            # Source room (kitchen) active session MUST be cleared (moved, NEVER copied).
            k_state = rooms.get_room_state("kitchen")
            assert k_state is not None
            assert k_state.active_session_id is None
            assert k_state.active_last_activity_at is None
            assert rooms.is_room_active("kitchen") is False

            # Dest room (office) holds moved session as active, previous office session as
            # Background conversation with its OWN preserved timestamp (t = 1050)!
            o_state = rooms.get_room_state("office")
            assert o_state is not None
            assert o_state.active_session_id == hk.stored_session_id
            assert o_state.active_last_activity_at == 1_150.0
            assert o_state.background_session_id == ho.stored_session_id
            assert o_state.background_last_activity_at == 1_050.0

            # Next wake in kitchen creates a brand-new Hermes session (never resumes S_k).
            clock.advance(20.0)
            hk_fresh = await rooms.resolve_session(hermes, "kitchen", device_id="kitchen-sim")
            assert hk_fresh.resumed is False
            assert hk_fresh.stored_session_id != hk.stored_session_id
            assert hk_fresh.stored_session_id != ho.stored_session_id

            # Persisted state survives restart with exact active & background timestamps intact.
            reloaded = RoomCoordinator(
                inactivity_timeout_s=1800.0, clock=clock, state_path=state_file
            )
            reloaded_office = reloaded.get_room_state("office")
            assert reloaded_office is not None
            assert reloaded_office.active_session_id == hk.stored_session_id
            assert reloaded_office.active_last_activity_at == 1_150.0
            assert reloaded_office.background_session_id == ho.stored_session_id
            assert reloaded_office.background_last_activity_at == 1_050.0

            # Invalid / same-room / unknown-room handoffs return None cleanly.
            assert (
                await rooms.handoff(
                    hermes, source_room_id="office", dest_room_id="office", dest_device_id="o"
                )
                is None
            )
            assert (
                await rooms.handoff(
                    hermes, source_room_id="garage", dest_room_id="office", dest_device_id="o"
                )
                is None
            )


async def test_room_coordinator_return_to_background_swaps_and_enforces_independent_timer() -> None:
    clock = FakeClock(start=2_000.0)
    rooms = RoomCoordinator(inactivity_timeout_s=1800.0, clock=clock)

    async with _TwoRoomFakeHermesServer(token="tok") as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        async with HermesClient(cfg) as hermes:
            # No background yet -> ("none").
            handle_none, status_none = await rooms.return_to_background(
                hermes, room_id="office", device_id="office-sim"
            )
            assert handle_none is None
            assert status_none == "none"

            hk = await rooms.resolve_session(hermes, "kitchen", device_id="kitchen-sim")
            clock.advance(20.0)  # t = 2020
            ho = await rooms.resolve_session(hermes, "office", device_id="office-sim")
            assert hk.stored_session_id is not None and ho.stored_session_id is not None
            hermes_srv.session_messages[ho.stored_session_id].append(
                {"role": "user", "content": "Draft the quarterly roadmap"}
            )

            # Handoff kitchen -> office at t = 2050. Office background S_o has timer at t = 2020.
            clock.advance(30.0)  # t = 2050
            moved = await rooms.handoff(
                hermes, source_room_id="kitchen", dest_room_id="office", dest_device_id="office-sim"
            )
            assert moved is not None

            # Activity in transferred thread S_k at t = 2500 updates active timer ONLY.
            clock.advance(450.0)  # t = 2500
            await rooms.on_activity("office", moved.hermes_session_id, device_id="office-sim")
            st = rooms.get_room_state("office")
            assert st is not None
            assert st.active_last_activity_at == 2_500.0
            assert st.background_last_activity_at == 2_020.0

            # Return before S_o expires (t = 2600, age 580 < 1800) -> restores S_o and backgrounds S_k!
            clock.advance(100.0)  # t = 2600
            restored, status = await rooms.return_to_background(
                hermes, room_id="office", device_id="office-sim"
            )
            assert status == "restored"
            assert restored is not None
            assert restored.stored_session_id == ho.stored_session_id
            assert restored.resumed is True
            assert restored.voice_history[0]["content"][0]["text"] == "Draft the quarterly roadmap"

            swapped = rooms.get_room_state("office")
            assert swapped is not None
            assert swapped.active_session_id == ho.stored_session_id
            assert swapped.active_last_activity_at == 2_600.0
            assert swapped.background_session_id == hk.stored_session_id
            # Displaced active thread S_k keeps its OWN last_activity_at (t = 2500)!
            assert swapped.background_last_activity_at == 2_500.0

            # Keep S_o active at t = 3500, then advance to t = 4350:
            # S_o age = 850 < 1800 (active), S_k background age = 4350 - 2500 = 1850 >= 1800 (expired!).
            clock.now = 3_500.0
            await rooms.on_activity("office", restored.hermes_session_id, device_id="office-sim")
            clock.now = 4_350.0
            assert rooms.is_room_active("office") is True
            assert rooms.is_background_active("office") is False
            assert rooms.has_expired_background("office") is True

            expired_handle, expired_status = await rooms.return_to_background(
                hermes, room_id="office", device_id="office-sim"
            )
            assert expired_handle is None
            assert expired_status == "expired"
            # Expiry MUST NOT delete Hermes history or Long-term memory.
            assert hk.stored_session_id in hermes_srv.sessions
            assert len(hermes_srv.long_term_memory) == 1


async def test_has_routing_candidates_zero_on_single_room_true_with_other_or_background() -> None:
    clock = FakeClock(start=5_000.0)
    rooms = RoomCoordinator(inactivity_timeout_s=600.0, clock=clock)

    async with _TwoRoomFakeHermesServer(token="tok") as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        async with HermesClient(cfg) as hermes:
            assert rooms.has_routing_candidates("kitchen") is False
            await rooms.resolve_session(hermes, "kitchen", device_id="k-1")
            # Single active room with no background -> False (zero llm.oneshot latency).
            assert rooms.has_routing_candidates("kitchen") is False

            # Second active room -> True for both.
            await rooms.resolve_session(hermes, "office", device_id="o-1")
            assert rooms.has_routing_candidates("kitchen") is True
            assert rooms.has_routing_candidates("office") is True

            # After handoff kitchen -> office: kitchen has no active session, office has background.
            await rooms.handoff(
                hermes, source_room_id="kitchen", dest_room_id="office", dest_device_id="o-1"
            )
            assert rooms.other_active_room_ids("office") == []
            assert rooms.has_routing_candidates("office") is True
            assert rooms.has_routing_candidates("kitchen") is True

            # After office background expires, office still detects expired background so explicit
            # return requests get a clean refusal rather than routing to the wrong thread.
            clock.advance(650.0)
            assert rooms.has_expired_background("office") is True
            assert rooms.has_routing_candidates("office") is True


# ---------------------------------------------------------------------------
# Unit & contract tests: Natural-language Handoff / Return router (llm.oneshot)
# ---------------------------------------------------------------------------


async def test_classify_room_routing_intent_natural_language_and_safe_fallbacks() -> None:
    def routing_oneshot(params: dict[str, Any]) -> dict[str, Any]:
        prompt = str(params.get("input") or params.get("prompt") or "").lower()
        if "bring over our cooking chat" in prompt:
            return {
                "text": json.dumps(
                    {
                        "action": "handoff",
                        "source_room": "KITCHEN",  # test case-insensitive normalization
                        "follow_up_prompt": "and add yeast to the list",
                    }
                )
            }
        if "back to what we were discussing" in prompt:
            return {
                "text": "```json\n{\"action\": \"return_background\", \"source_room\": null, \"follow_up_prompt\": null}\n```"
            }
        if "hallucinated room" in prompt:
            return {
                "text": json.dumps(
                    {"action": "handoff", "source_room": "attic", "follow_up_prompt": None}
                )
            }
        if "corrupt json" in prompt:
            return {"text": "not valid json at all"}
        return {"text": json.dumps({"action": "none", "source_room": None, "follow_up_prompt": None})}

    async with _TwoRoomFakeHermesServer(token="tok") as hermes_srv:
        hermes_srv.oneshot_behavior = routing_oneshot
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        async with HermesClient(cfg) as hermes:
            # Zero candidates -> ZERO llm.oneshot RPC calls!
            d0 = await classify_room_routing_intent(
                hermes,
                utterance="Bring over our cooking chat",
                current_room_id="office",
                other_active_rooms=[],
                has_background=False,
                background_expired=False,
            )
            assert d0 == HandoffDecision(action="none")
            assert hermes_srv.oneshot_calls == []

            # Natural-language handoff with follow-up prompt (case-normalized source_room).
            d1 = await classify_room_routing_intent(
                hermes,
                utterance="Bring over our cooking chat and add yeast to the list",
                current_room_id="office",
                other_active_rooms=["kitchen"],
                has_background=False,
            )
            assert d1 == HandoffDecision(
                action="handoff",
                source_room="kitchen",
                follow_up_prompt="and add yeast to the list",
            )

            # Natural-language return to background (with markdown-fenced JSON response).
            d2 = await classify_room_routing_intent(
                hermes,
                utterance="Take me back to what we were discussing before",
                current_room_id="office",
                other_active_rooms=[],
                has_background=True,
            )
            assert d2 == HandoffDecision(action="return_background")

            # Unknown / hallucinated source room safely falls back to action="none".
            d3 = await classify_room_routing_intent(
                hermes,
                utterance="Try hallucinated room",
                current_room_id="office",
                other_active_rooms=["kitchen"],
                has_background=False,
            )
            assert d3 == HandoffDecision(action="none")

            # Unparseable LLM output safely falls back to action="none".
            d4 = await classify_room_routing_intent(
                hermes,
                utterance="Trigger corrupt json",
                current_room_id="office",
                other_active_rooms=["kitchen"],
                has_background=False,
            )
            assert d4 == HandoffDecision(action="none")

            # Ordinary mention of another room ("Turn off the kitchen lights") -> action="none".
            d5 = await classify_room_routing_intent(
                hermes,
                utterance="Turn off the kitchen lights",
                current_room_id="office",
                other_active_rooms=["kitchen"],
                has_background=False,
            )
            assert d5 == HandoffDecision(action="none")

    # Verify handoff.py has ZERO hardcoded command phrase matching against user utterances.
    handoff_src = Path("src/hermes_voice_bridge/coordinator/handoff.py").read_text(encoding="utf-8")
    assert "continue the kitchen" not in handoff_src.lower()
    assert "go back to our previous" not in handoff_src.lower()


# ---------------------------------------------------------------------------
# End-to-end two-room tests: BridgeServer + FakeHermesServer + LoopbackGptLivePeer
# + two SimulatedRoomClient instances (kitchen & office)
# ---------------------------------------------------------------------------


async def test_e2e_single_room_turn_makes_zero_oneshot_routing_calls() -> None:
    """Single-room turns with no other active rooms or background thread incur ZERO llm.oneshot calls."""
    async with _TwoRoomFakeHermesServer(token="single-tok", auto_trigger_delegation=False) as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="single-tok")
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            delegation_settle_s=0.04,
            delegation_hold_max_s=0.2,
        ) as bridge:
            async with SimulatedRoomClient(
                bridge.base_url, "kitchen", device_id="kitchen-sim"
            ) as kitchen:
                await kitchen.wake()
                await kitchen.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None

                peer.emit_transcript_and_delegation(
                    ["What is the boiling point of water?"], delegation_id="del_single"
                )
                await kitchen.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "boiling point" in f.get("text", ""),
                )
                await kitchen.hangup()
                await kitchen.wait_for_control("session_ended")

        assert hermes_srv.oneshot_calls == []
        assert len(hermes_srv.submitted_prompts) == 1


async def test_e2e_two_rooms_independent_sessions_and_wake_switches_device_without_interrupt() -> None:
    """Two rooms keep completely independent Hermes sessions; waking office while kitchen is live
    closes kitchen's Live voice connection cleanly (switched_room) WITHOUT calling session.interrupt
    on kitchen's in-flight Hermes turn and WITHOUT transferring kitchen's thread.
    """
    kitchen_turn_started = asyncio.Event()
    allow_kitchen_finish = asyncio.Event()
    kitchen_finished = asyncio.Event()

    async def two_room_prompt(
        server: FakeHermesServer,
        ws: web.WebSocketResponse,
        state: FakeSessionState,
        prompt_record: dict[str, Any],
    ) -> None:
        sid = state.session_id
        text = str(prompt_record.get("text", ""))
        if "slow soup recipe" in text.lower():
            kitchen_turn_started.set()
            await server.send_ws_notification(
                ws, "tool.start", {"session_id": sid, "tool": "recipe_lookup"}
            )
            await allow_kitchen_finish.wait()
            reply = "Simmer the soup for forty minutes."
            assert isinstance(server, _TwoRoomFakeHermesServer)
            server.session_messages.setdefault(state.stored_session_id, []).extend(
                [{"role": "user", "content": text}, {"role": "assistant", "content": reply}]
            )
            await server.send_ws_notification(
                ws, "message.complete", {"session_id": sid, "text": reply}
            )
            kitchen_finished.set()
        else:
            reply = f"Office reply: {text}"
            assert isinstance(server, _TwoRoomFakeHermesServer)
            server.session_messages.setdefault(state.stored_session_id, []).extend(
                [{"role": "user", "content": text}, {"role": "assistant", "content": reply}]
            )
            await server.send_ws_notification(
                ws, "message.complete", {"session_id": sid, "text": reply}
            )

    async with _TwoRoomFakeHermesServer(token="ind-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.prompt_behavior = two_room_prompt
        hermes_srv.oneshot_behavior = lambda params: {
            "text": json.dumps({"action": "none", "source_room": None, "follow_up_prompt": None})
        }
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="ind-tok")
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            delegation_settle_s=0.04,
            delegation_hold_max_s=0.2,
        ) as bridge:
            async with (
                SimulatedRoomClient(bridge.base_url, "kitchen", device_id="kitchen-sim") as kitchen,
                SimulatedRoomClient(bridge.base_url, "office", device_id="office-sim") as office,
            ):
                await kitchen.wake()
                await kitchen.wait_for_state("listening")
                peer_k = hermes_srv.last_peer
                assert peer_k is not None

                peer_k.emit_transcript_and_delegation(
                    ["Find a slow soup recipe"], delegation_id="del_k_slow"
                )
                await asyncio.wait_for(kitchen_turn_started.wait(), timeout=5.0)
                await kitchen.wait_for_state("thinking")

                # Wake office while kitchen is live & thinking!
                await office.wake()
                await office.wait_for_state("listening")
                ended_k = await kitchen.wait_for_control("session_ended", timeout_s=5.0)
                assert ended_k["reason"] == "switched_room"
                assert kitchen.current_state == "idle"
                assert bridge.coordinator.active_room_id == "office"

                # MUST NEVER call session.interrupt on kitchen's in-flight Hermes turn!
                assert not any(m == "session.interrupt" for m, _ in hermes_srv.control_calls)

                # Ask an office question on office's own independent Hermes session.
                peer_o = hermes_srv.last_peer
                assert peer_o is not None and peer_o is not peer_k
                peer_o.emit_transcript_and_delegation(
                    ["Summarize my afternoon meetings"], delegation_id="del_o_1"
                )
                await office.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Office reply: Summarize my afternoon meetings" in f.get("text", ""),
                )

                # Release kitchen's slow turn while office is still live -> completes in Hermes
                # without leaking into office!
                allow_kitchen_finish.set()
                await asyncio.wait_for(kitchen_finished.wait(), timeout=5.0)
                await asyncio.sleep(0.1)

                assert all("Simmer the soup" not in t["text"] for t in office.transcripts)
                assert not any(m == "session.interrupt" for m, _ in hermes_srv.control_calls)

                await office.hangup()
                await office.wait_for_control("session_ended")

        # Verify two completely independent Hermes sessions & transcripts.
        assert len(hermes_srv.submitted_prompts) == 2
        sid_k = hermes_srv.submitted_prompts[0]["stored_session_id"]
        sid_o = hermes_srv.submitted_prompts[1]["stored_session_id"]
        assert sid_k != sid_o
        assert "Active Room: kitchen | Device: kitchen-sim" in hermes_srv.submitted_prompts[0]["voice_context"]
        assert "Active Room: office | Device: office-sim" in hermes_srv.submitted_prompts[1]["voice_context"]
        assert len(hermes_srv.session_messages[sid_k]) == 2
        assert len(hermes_srv.session_messages[sid_o]) == 2


async def test_e2e_natural_language_handoff_moves_thread_updates_context_and_kitchen_starts_fresh() -> None:
    """Explicit natural-language Handoff (kitchen -> office) moves S_k to office, updates room &
    device context to office, parks S_o as office's Background conversation, never writes the
    handoff utterance into S_o, and next wake in kitchen creates a fresh Hermes session.
    """
    clock = FakeClock(start=10_000.0)
    rooms = RoomCoordinator(inactivity_timeout_s=1800.0, clock=clock)

    def handoff_oneshot(params: dict[str, Any]) -> dict[str, Any]:
        prompt = str(params.get("input") or params.get("prompt") or "").lower()
        # Unconventional natural-language handoff phrasing (zero hardcoded command phrases).
        if "pick up our sourdough talk from the kitchen" in prompt:
            return {
                "text": json.dumps(
                    {
                        "action": "handoff",
                        "source_room": "kitchen",
                        "follow_up_prompt": "What temperature should the Dutch oven be?",
                    }
                )
            }
        return {"text": json.dumps({"action": "none", "source_room": None, "follow_up_prompt": None})}

    async with _TwoRoomFakeHermesServer(token="ho-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.oneshot_behavior = handoff_oneshot
        hermes_srv.default_reply_template = "Answer: {prompt}"
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="ho-tok",
            room_inactivity_timeout_s=1800.0,
        )
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            room_provider=rooms,
            delegation_settle_s=0.04,
            delegation_hold_max_s=0.2,
        ) as bridge:
            async with (
                SimulatedRoomClient(bridge.base_url, "kitchen", device_id="kitchen-sim") as kitchen,
                SimulatedRoomClient(bridge.base_url, "office", device_id="office-sim") as office,
            ):
                # 1. Start a Room conversation S_k in kitchen.
                await kitchen.wake()
                await kitchen.wait_for_state("listening")
                peer_k1 = hermes_srv.last_peer
                assert peer_k1 is not None

                peer_k1.emit_transcript_and_delegation(
                    ["Let's plan a sourdough loaf for tonight"], delegation_id="del_k1"
                )
                await kitchen.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "sourdough loaf" in f.get("text", ""),
                )
                await kitchen.hangup()
                await kitchen.wait_for_control("session_ended")

                # 2. Start an independent Room conversation S_o in office.
                clock.advance(30.0)
                await office.wake()
                await office.wait_for_state("listening")
                peer_o = hermes_srv.last_peer
                assert peer_o is not None

                peer_o.emit_transcript_and_delegation(
                    ["Review the Q3 budget notes"], delegation_id="del_o1"
                )
                await office.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Q3 budget" in f.get("text", ""),
                )
                await office.playback_done()

                # 3. Request natural-language Handoff (kitchen -> office) with a follow-up question.
                clock.advance(45.0)
                idx_before_ho = len(office.all_control_frames)
                peer_o.emit_transcript_and_delegation(
                    [
                        "Pick up our sourdough talk from the kitchen and tell me what temperature the Dutch oven should be"
                    ],
                    delegation_id="del_ho",
                )
                await office.wait_for_control(
                    "transcript",
                    start_index=idx_before_ho,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "What temperature should the Dutch oven be?" in f.get("text", ""),
                )

                # Verify room_status emitted to office shows active + background conversation.
                await office.wait_for_control(
                    "room_status",
                    start_index=idx_before_ho,
                    predicate=lambda f: f.get("conversation", {}).get("has_background_conversation")
                    is True,
                )

                # Verify GPT-Live peer in office received commentary context note about handoff.
                commentaries = [
                    ev
                    for ev in peer_o.received_events
                    if ev.get("channel") == "commentary"
                ]
                assert any(
                    "handoff" in str(ev.get("content", "")).lower()
                    and "office" in str(ev.get("content", "")).lower()
                    for ev in commentaries
                )

                await office.hangup()
                await office.wait_for_control("session_ended", start_index=idx_before_ho)

                # 4. Next normal wake in kitchen MUST create a brand-new Hermes session (NOT S_k)!
                clock.advance(20.0)
                idx_k2 = len(kitchen.all_control_frames)
                await kitchen.wake()
                await kitchen.wait_for_state("listening", start_index=idx_k2)
                peer_k2 = hermes_srv.last_peer
                assert peer_k2 is not None

                peer_k2.emit_transcript_and_delegation(
                    ["Set a five minute tea timer"], delegation_id="del_k2"
                )
                await kitchen.wait_for_control(
                    "transcript",
                    start_index=idx_k2,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "tea timer" in f.get("text", ""),
                )
                await kitchen.hangup()
                await kitchen.wait_for_control("session_ended", start_index=idx_k2)

        # Assertions on Hermes session routing & context updates:
        assert len(hermes_srv.submitted_prompts) == 4
        p_k1, p_o1, p_ho_followup, p_k2 = hermes_srv.submitted_prompts
        s_k = p_k1["stored_session_id"]
        s_o = p_o1["stored_session_id"]
        s_k2 = p_k2["stored_session_id"]

        assert s_k != s_o
        # Follow-up prompt went to S_k (moved into office) with ONLY follow_up_prompt text!
        assert p_ho_followup["stored_session_id"] == s_k
        assert p_ho_followup["text"] == "What temperature should the Dutch oven be?"
        assert "Active Room: office | Device: office-sim" in p_ho_followup["voice_context"]
        assert "metadata" not in p_ho_followup
        assert isinstance(p_ho_followup.get("submission_id"), str) and p_ho_followup["submission_id"]

        # Displaced office thread S_o NEVER received the handoff utterance!
        s_o_texts = [m["content"] for m in hermes_srv.session_messages[s_o]]
        assert all("sourdough" not in t.lower() for t in s_o_texts)
        assert all("pick up" not in t.lower() for t in s_o_texts)

        # Office background holds S_o; kitchen fresh wake created S_k2 != S_k.
        assert rooms.get_room_state("office").background_session_id == s_o  # type: ignore[union-attr]
        assert s_k2 != s_k and s_k2 != s_o


async def test_e2e_handoff_confirm_and_return_to_background_before_and_after_expiry() -> None:
    """Explicit return in office before expiry restores S_o and backgrounds S_k;
    activity in transferred thread S_k does NOT extend S_o's independent timer;
    after background expiry, return is cleanly refused without deleting history or memory.
    """
    clock = FakeClock(start=20_000.0)
    rooms = RoomCoordinator(inactivity_timeout_s=1800.0, clock=clock)

    def routing_oneshot(params: dict[str, Any]) -> dict[str, Any]:
        prompt = str(params.get("input") or params.get("prompt") or "").lower()
        if "bring the kitchen discussion in here" in prompt:
            return {
                "text": json.dumps(
                    {"action": "handoff", "source_room": "kitchen", "follow_up_prompt": None}
                )
            }
        if "go back to our earlier thread" in prompt or "return to the previous discussion" in prompt:
            return {
                "text": json.dumps(
                    {"action": "return_background", "source_room": None, "follow_up_prompt": None}
                )
            }
        return {"text": json.dumps({"action": "none", "source_room": None, "follow_up_prompt": None})}

    async with _TwoRoomFakeHermesServer(token="bg-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.oneshot_behavior = routing_oneshot
        hermes_srv.default_reply_template = "Noted: {prompt}"
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="bg-tok",
            room_inactivity_timeout_s=1800.0,
        )
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            room_provider=rooms,
            delegation_settle_s=0.04,
            delegation_hold_max_s=0.2,
        ) as bridge:
            async with (
                SimulatedRoomClient(bridge.base_url, "kitchen", device_id="kitchen-sim") as kitchen,
                SimulatedRoomClient(bridge.base_url, "office", device_id="office-sim") as office,
            ):
                # 1. Kitchen creates S_k at t=20000.
                await kitchen.wake()
                await kitchen.wait_for_state("listening")
                peer_k = hermes_srv.last_peer
                assert peer_k is not None
                peer_k.emit_transcript_and_delegation(["Kitchen turn one"], delegation_id="del_k1")
                await kitchen.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Kitchen turn one" in f.get("text", ""),
                )
                await kitchen.hangup()
                await kitchen.wait_for_control("session_ended")

                # 2. Office creates S_o at t=20020.
                clock.advance(20.0)  # t = 20020
                await office.wake()
                await office.wait_for_state("listening")
                peer_o = hermes_srv.last_peer
                assert peer_o is not None
                peer_o.emit_transcript_and_delegation(["Office turn one"], delegation_id="del_o1")
                await office.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Office turn one" in f.get("text", ""),
                )
                await office.playback_done()

                s_k = hermes_srv.submitted_prompts[0]["stored_session_id"]
                s_o = hermes_srv.submitted_prompts[1]["stored_session_id"]
                assert s_k != s_o

                # 3. Handoff kitchen -> office WITHOUT follow-up prompt -> confirms aloud, no extra prompt.submit.
                clock.advance(30.0)  # t = 20050
                idx1 = len(office.all_control_frames)
                peer_o.emit_transcript_and_delegation(
                    ["Bring the kitchen discussion in here"], delegation_id="del_ho_only"
                )
                await office.wait_for_control(
                    "transcript",
                    start_index=idx1,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "kitchen" in f.get("text", "").lower(),
                )
                await office.playback_done()
                assert len(hermes_srv.submitted_prompts) == 2

                # 4. Return to background BEFORE expiry (t = 20100) -> restores S_o, backgrounds S_k!
                clock.advance(50.0)  # t = 20100
                idx2 = len(office.all_control_frames)
                peer_o.emit_transcript_and_delegation(
                    ["Go back to our earlier thread"], delegation_id="del_ret1"
                )
                await office.wait_for_control(
                    "transcript",
                    start_index=idx2,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "previous" in f.get("text", "").lower(),
                )
                await office.playback_done()

                st_after_ret = rooms.get_room_state("office")
                assert st_after_ret is not None
                assert st_after_ret.active_session_id == s_o
                assert st_after_ret.background_session_id == s_k
                assert st_after_ret.background_last_activity_at == 20_050.0

                # Follow-up in office goes to restored S_o.
                idx3 = len(office.all_control_frames)
                peer_o.emit_transcript_and_delegation(["Office turn two"], delegation_id="del_o2")
                await office.wait_for_control(
                    "transcript",
                    start_index=idx3,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Office turn two" in f.get("text", ""),
                )
                await office.playback_done()
                assert hermes_srv.submitted_prompts[-1]["stored_session_id"] == s_o

                # 5. Advance 1000s (t = 21100): activity in active thread S_o MUST NOT extend S_k's
                # independent background timer (still at t = 20050)!
                clock.advance(1000.0)  # t = 21100
                idx4 = len(office.all_control_frames)
                peer_o.emit_transcript_and_delegation(["Office turn three"], delegation_id="del_o3")
                await office.wait_for_control(
                    "transcript",
                    start_index=idx4,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Office turn three" in f.get("text", ""),
                )
                await office.playback_done()
                assert rooms.get_room_state("office").background_last_activity_at == 20_050.0  # type: ignore[union-attr]

                # 6. Advance to t = 21900: S_k background age = 1850s >= 1800s (EXPIRED!), while
                # S_o active age = 800s < 1800s (still active!).
                clock.now = 21_900.0
                prompts_before_refusal = len(hermes_srv.submitted_prompts)
                idx5 = len(office.all_control_frames)
                peer_o.emit_transcript_and_delegation(
                    ["Return to the previous discussion"], delegation_id="del_ret_exp"
                )
                refusal = await office.wait_for_control(
                    "transcript",
                    start_index=idx5,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "expired" in f.get("text", "").lower(),
                )
                assert "no longer available" in refusal["text"].lower()
                # Refused cleanly: stayed on S_o, zero extra prompt.submit, history & memory intact!
                assert len(hermes_srv.submitted_prompts) == prompts_before_refusal
                assert rooms.get_room_state("office").active_session_id == s_o  # type: ignore[union-attr]
                assert s_k in hermes_srv.sessions
                assert len(hermes_srv.session_messages[s_k]) == 2
                assert hermes_srv.long_term_memory == ["User likes espresso in the morning."]

                await office.hangup()
                await office.wait_for_control("session_ended", start_index=idx5)


async def test_e2e_late_reply_and_late_approval_strictly_isolated_across_room_switch_and_handoff() -> None:
    """Late replies, tool updates, AND late approval/clarify requests from a disconnected room OR
    a displaced/handed-off thread MUST NEVER be spoken into another room or conversation.
    """
    kitchen_ws_holder: list[tuple[web.WebSocketResponse, str]] = []
    office_ws_holder: list[tuple[web.WebSocketResponse, str]] = []
    kitchen_started = asyncio.Event()
    release_kitchen_late = asyncio.Event()
    kitchen_late_done = asyncio.Event()

    async def isolation_prompt(
        server: FakeHermesServer,
        ws: web.WebSocketResponse,
        state: FakeSessionState,
        prompt_record: dict[str, Any],
    ) -> None:
        sid = state.session_id
        text = str(prompt_record.get("text", ""))
        if "kitchen slow job" in text.lower():
            kitchen_ws_holder.append((ws, sid))
            kitchen_started.set()
            await release_kitchen_late.wait()
            # Emit late tool event, late approval request (fire-and-forget), AND late reply for S_k!
            await server.send_ws_notification(
                ws, "tool.progress", {"session_id": sid, "tool": "oven", "message": "KITCHEN_LATE_TOOL"}
            )
            # Fire a late server->client approval request on S_k with short timeout (should go unanswered!).
            approval_task = asyncio.create_task(
                server.send_server_request(
                    ws,
                    "approval",
                    {
                        "session_id": sid,
                        "request_id": "late_app_k",
                        "prompt": "KITCHEN_SECRET_APPROVAL_SHOULD_NOT_LEAK?",
                        "choices": ["once", "deny"],
                    },
                    timeout_s=0.4,
                )
            )
            await asyncio.sleep(0.05)
            await server.send_ws_notification(
                ws,
                "message.delta",
                {"session_id": sid, "delta": "KITCHEN_SECRET_LATE_DELTA. "},
            )
            await server.send_ws_notification(
                ws,
                "message.complete",
                {"session_id": sid, "text": "KITCHEN_SECRET_LATE_DELTA. KITCHEN_SECRET_LATE_FINAL."},
            )
            try:
                await approval_task
            except TimeoutError:
                pass
            kitchen_late_done.set()
            return

        if "office baseline" in text.lower():
            office_ws_holder.append((ws, sid))
        reply = f"Clean reply for {text}"
        await server.send_ws_notification(
            ws, "message.complete", {"session_id": sid, "text": reply}
        )

    def routing_oneshot(params: dict[str, Any]) -> dict[str, Any]:
        prompt = str(params.get("input") or params.get("prompt") or "").lower()
        if "bring kitchen here" in prompt:
            return {
                "text": json.dumps(
                    {"action": "handoff", "source_room": "kitchen", "follow_up_prompt": None}
                )
            }
        return {"text": json.dumps({"action": "none", "source_room": None, "follow_up_prompt": None})}

    async with _TwoRoomFakeHermesServer(token="iso-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.prompt_behavior = isolation_prompt
        hermes_srv.oneshot_behavior = routing_oneshot
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="iso-tok",
            silence_timeout_s=5.0,
        )
        policy = VoiceResiliencePolicy(config=cfg)
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            resilience_policy=policy,
            delegation_settle_s=0.04,
            delegation_hold_max_s=0.2,
        ) as bridge:
            async with (
                SimulatedRoomClient(bridge.base_url, "kitchen", device_id="kitchen-sim") as kitchen,
                SimulatedRoomClient(bridge.base_url, "office", device_id="office-sim") as office,
            ):
                # Part A: Slow turn starts in kitchen (S_k), then office wakes on S_o.
                await kitchen.wake()
                await kitchen.wait_for_state("listening")
                peer_k = hermes_srv.last_peer
                assert peer_k is not None
                peer_k.emit_transcript_and_delegation(["Run kitchen slow job"], delegation_id="del_k")
                await asyncio.wait_for(kitchen_started.wait(), timeout=5.0)

                await office.wake()
                await office.wait_for_state("listening")
                await kitchen.wait_for_control("session_ended")
                peer_o = hermes_srv.last_peer
                assert peer_o is not None

                # Release kitchen's late tool event, late approval, AND late reply while office is live!
                release_kitchen_late.set()
                await asyncio.wait_for(kitchen_late_done.wait(), timeout=5.0)
                await asyncio.sleep(0.1)

                # Assert ZERO leakage into office!
                office_raw = "\n".join(peer_o.received_raw_frames)
                assert "KITCHEN_SECRET_LATE_DELTA" not in office_raw
                assert "KITCHEN_SECRET_LATE_FINAL" not in office_raw
                assert "KITCHEN_SECRET_APPROVAL" not in office_raw
                assert "KITCHEN_LATE_TOOL" not in office_raw
                assert all("KITCHEN_SECRET" not in t["text"] for t in office.transcripts)
                assert hermes_srv.approval_responses == []
                assert policy.has_pending_server_request() is False

                # Office completes its own turn cleanly on S_o.
                peer_o.emit_transcript_and_delegation(["Office baseline check"], delegation_id="del_o")
                await office.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Clean reply for Office baseline check" in f.get("text", ""),
                )
                await office.playback_done()

                # Part B: Hand off S_k into office (displacing S_o), then inject a late reply AND
                # late approval/clarify from displaced S_o -> MUST NEVER be spoken into office!
                idx_ho = len(office.all_control_frames)
                peer_o.emit_transcript_and_delegation(["Bring kitchen here"], delegation_id="del_ho")
                await office.wait_for_control(
                    "transcript",
                    start_index=idx_ho,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "kitchen" in f.get("text", "").lower(),
                )
                await office.playback_done()

                assert office_ws_holder
                ws_o, displaced_s_o = office_ws_holder[0]
                await hermes_srv.send_ws_notification(
                    ws_o,
                    "message.complete",
                    {"session_id": displaced_s_o, "text": "DISPLACED_OFFICE_LATE_REPLY"},
                )
                late_displaced_app = asyncio.create_task(
                    hermes_srv.send_server_request(
                        ws_o,
                        "approval",
                        {
                            "session_id": displaced_s_o,
                            "request_id": "late_app_displaced_o",
                            "prompt": "DISPLACED_OFFICE_APPROVAL?",
                            "choices": ["once", "deny"],
                        },
                        timeout_s=0.3,
                    )
                )
                late_displaced_clarify = asyncio.create_task(
                    hermes_srv.send_server_request(
                        ws_o,
                        "clarify",
                        {
                            "session_id": displaced_s_o,
                            "request_id": "late_clr_displaced_o",
                            "question": "DISPLACED_OFFICE_CLARIFY?",
                        },
                        timeout_s=0.3,
                    )
                )
                for task in (late_displaced_app, late_displaced_clarify):
                    try:
                        await task
                    except TimeoutError:
                        pass

                office_raw_after = "\n".join(peer_o.received_raw_frames)
                assert "DISPLACED_OFFICE_LATE_REPLY" not in office_raw_after
                assert "DISPLACED_OFFICE_APPROVAL" not in office_raw_after
                assert "DISPLACED_OFFICE_CLARIFY" not in office_raw_after
                assert hermes_srv.approval_responses == []
                assert hermes_srv.clarify_responses == []
                assert policy.has_pending_server_request() is False

                await office.hangup()
                await office.wait_for_control("session_ended", start_index=idx_ho)


async def test_e2e_return_to_background_with_followup_prompt_and_pending_approval_precedence() -> None:
    """Return to background with a follow-up prompt submits ONLY the follow-up to the restored
    session, and pending Approvals always take precedence over room routing when two rooms are active.
    """
    clock = FakeClock(start=30_000.0)
    rooms = RoomCoordinator(inactivity_timeout_s=1800.0, clock=clock)
    routing_prompts_seen: list[str] = []

    async def approval_or_reply(
        server: FakeHermesServer,
        ws: web.WebSocketResponse,
        state: FakeSessionState,
        prompt_record: dict[str, Any],
    ) -> None:
        sid = state.session_id
        text = str(prompt_record.get("text", ""))
        if "archive old invoices" in text.lower():
            decision = await server.send_server_request(
                ws,
                "approval",
                {
                    "session_id": sid,
                    "prompt": "Archive old invoices now?",
                    "choices": ["once", "deny"],
                },
                timeout_s=10.0,
            )
            reply = "Invoices archived." if decision.get("approved") else "Archive cancelled."
            await server.send_ws_notification(
                ws, "message.complete", {"session_id": sid, "text": reply}
            )
            return
        reply = f"Done: {text}"
        await server.send_ws_notification(
            ws, "message.complete", {"session_id": sid, "text": reply}
        )

    def combined_oneshot(params: dict[str, Any]) -> dict[str, Any]:
        system = str(params.get("instructions") or params.get("system") or "").lower()
        prompt = str(params.get("input") or params.get("prompt") or "")
        if "approval request" in prompt.lower() or "approval" in system:
            if "yes archive them" in prompt.lower():
                return {"text": json.dumps({"decision": "once"})}
            return {"text": json.dumps({"decision": "ambiguous"})}

        routing_prompts_seen.append(prompt)
        lower = prompt.lower()
        if "switch to kitchen chat" in lower:
            return {
                "text": json.dumps(
                    {"action": "handoff", "source_room": "kitchen", "follow_up_prompt": None}
                )
            }
        if "back to office notes and archive old invoices" in lower:
            return {
                "text": json.dumps(
                    {
                        "action": "return_background",
                        "source_room": None,
                        "follow_up_prompt": "Archive old invoices",
                    }
                )
            }
        return {"text": json.dumps({"action": "none", "source_room": None, "follow_up_prompt": None})}

    async with _TwoRoomFakeHermesServer(token="retf-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.prompt_behavior = approval_or_reply
        hermes_srv.oneshot_behavior = combined_oneshot
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="retf-tok",
            room_inactivity_timeout_s=1800.0,
            silence_timeout_s=5.0,
        )
        policy = VoiceResiliencePolicy(config=cfg)
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            room_provider=rooms,
            resilience_policy=policy,
            delegation_settle_s=0.04,
            aside_settle_s=0.04,
        ) as bridge:
            async with (
                SimulatedRoomClient(bridge.base_url, "kitchen", device_id="kitchen-sim") as kitchen,
                SimulatedRoomClient(bridge.base_url, "office", device_id="office-sim") as office,
            ):
                await kitchen.wake()
                await kitchen.wait_for_state("listening")
                peer_k = hermes_srv.last_peer
                assert peer_k is not None
                peer_k.emit_transcript_and_delegation(["Kitchen grocery note"], delegation_id="dk1")
                await kitchen.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Kitchen grocery note" in f.get("text", ""),
                )
                await kitchen.hangup()
                await kitchen.wait_for_control("session_ended")

                await office.wake()
                await office.wait_for_state("listening")
                peer_o = hermes_srv.last_peer
                assert peer_o is not None
                peer_o.emit_transcript_and_delegation(["Office invoice note"], delegation_id="do1")
                await office.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Office invoice note" in f.get("text", ""),
                )
                await office.playback_done()

                s_k = hermes_srv.submitted_prompts[0]["stored_session_id"]
                s_o = hermes_srv.submitted_prompts[1]["stored_session_id"]

                # Handoff kitchen -> office.
                idx1 = len(office.all_control_frames)
                peer_o.emit_transcript_and_delegation(["Switch to kitchen chat"], delegation_id="dho")
                await office.wait_for_control(
                    "transcript",
                    start_index=idx1,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "kitchen" in f.get("text", "").lower(),
                )
                await office.playback_done()

                # Return to office background WITH a follow-up prompt that triggers an Approval!
                idx2 = len(office.all_control_frames)
                peer_o.emit_transcript_and_delegation(
                    ["Back to office notes and archive old invoices"], delegation_id="dret"
                )
                await office.wait_for_control(
                    "transcript",
                    start_index=idx2,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Archive old invoices now?" in f.get("text", ""),
                )
                idx3 = len(office.all_control_frames)
                await office.playback_done()
                await office.wait_for_state("listening", start_index=idx3)

                routing_calls_before_approval = len(routing_prompts_seen)
                # Reply WITH delegation.created -> Approval policy MUST consume it before routing!
                peer_o.emit_transcript_and_delegation(["Yes archive them"], delegation_id="dapp")
                await office.wait_for_control(
                    "transcript",
                    start_index=idx3,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Invoices archived." in f.get("text", ""),
                )

                assert len(routing_prompts_seen) == routing_calls_before_approval
                assert len(hermes_srv.approval_responses) == 1
                assert hermes_srv.approval_responses[0]["approved"] is True
                assert len(hermes_srv.submitted_prompts) == 3
                assert hermes_srv.submitted_prompts[2]["stored_session_id"] == s_o
                assert hermes_srv.submitted_prompts[2]["text"] == "Archive old invoices"
                assert rooms.get_room_state("office").background_session_id == s_k  # type: ignore[union-attr]

                await office.hangup()
                await office.wait_for_control("session_ended", start_index=idx3)


async def test_two_room_browser_simulator_serves_kitchen_office_ui_cleanly() -> None:
    """Browser simulator serves two-room kitchen/office UI cleanly with zero direct GPT-Live calls."""
    async with _TwoRoomFakeHermesServer(token="ui-tok") as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="ui-tok")
        async with BridgeServer(cfg, host="127.0.0.1", port=0) as bridge:
            async with aiohttp.ClientSession() as http:
                async with http.get(f"{bridge.base_url}/") as resp:
                    assert resp.status == 200
                    html = await resp.text()
                    assert "kitchen-sim" in html
                    assert "office-sim" in html
                    assert 'data-room-card="kitchen"' in html
                    assert 'data-room-card="office"' in html
                    assert 'value="custom"' in html
                    assert "switch-banner" in html

                async with http.get(f"{bridge.base_url}/static/app.js") as resp:
                    assert resp.status == 200
                    js = await resp.text()
                    assert "kitchen-sim" in js
                    assert "office-sim" in js
                    assert "room_status" in js
                    assert "switched_room" in js
                    assert "/ws/room/" in js
                    assert "realtime/calls" not in js
                    assert "api.openai.com" not in js
                    assert "chatgpt.com" not in js

                async with http.get(f"{bridge.base_url}/static/style.css") as resp:
                    assert resp.status == 200
                    css = await resp.text()
                    assert ".rooms-grid" in css
                    assert ".room-card" in css

                async with http.get(f"{bridge.base_url}/healthz") as resp:
                    assert resp.status == 200
                    health = await resp.json()
                    assert health["ok"] is True
                    assert "rooms" in health
