"""End-to-end and contract tests for Ticket 4: Room conversation continuity, inactivity expiry,
and Hindsight Long-term memory preservation.

Exercises the real ``BridgeServer`` (``VoiceCoordinator`` + ``RoomTransport``) +
``RoomCoordinator`` + ``FakeHermesServer`` + ``LoopbackGptLivePeer`` + ``SimulatedRoomClient``.
"""

from __future__ import annotations

import ast
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from hermes_voice_bridge.app import BridgeServer
from hermes_voice_bridge.config import BridgeConfig
from hermes_voice_bridge.coordinator.rooms import (
    DEFAULT_LIVE_HISTORY_MAX_CHARS,
    DEFAULT_LIVE_HISTORY_MAX_MESSAGES,
    OVERSIZED_TURN_GAP_NOTE,
    RoomCoordinator,
    RoomState,
    to_live_history,
)
from hermes_voice_bridge.coordinator.session import RoomSessionHandle, RoomSessionProvider
from hermes_voice_bridge.hermes.client import HermesClient
from tests.harness.fake_hermes import FakeHermesServer, FakeSessionState
from tests.harness.room_client import SimulatedRoomClient


class FakeClock:
    """Deterministic injectable clock for testing inactivity expiry without sleeping."""

    def __init__(self, start: float = 10_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class _MemoryAwareFakeHermesServer(FakeHermesServer):
    """FakeHermesServer extended with per-session transcripts and simulated Hindsight memory.

    Mirrors unmodified Hermes Gateway behavior:
    - Each Hermes session stores its own transcript (``session_messages``) which is returned
      by ``session.resume`` and NEVER deleted by ``session.detach``.
    - Profile-level **Long-term memory** (simulated Hindsight inside Hermes, never in the bridge)
      persists retained facts across fresh conversations without leaking prior transcripts.
    - Optionally assigns fresh runtime ``session_id`` values distinct from ``stored_session_id``
      on ``session.resume``.
    """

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
        self.long_term_memory: list[str] = []
        self.detached_ids: list[str] = []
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
            self.detached_ids.append(sid)
            # Detach stops active attachment; NEVER deletes chat history or Long-term memory.
            return {"session_id": sid, "detached": True}

        if method == "prompt.submit":
            sid = str(params.get("session_id", ""))
            state = self._resolve_state(sid)
            if state is None:
                raise ValueError(f"Unknown session_id: {sid}")
            # Normalize to stored_session_id key lookup for base runner while replying on runtime sid.
            state.execution_generation += 1
            record = dict(
                params,
                stored_session_id=state.stored_session_id,
                execution_generation=state.execution_generation,
            )
            state.prompts.append(record)
            self.submitted_prompts.append(record)

            import asyncio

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
        lower = prompt_text.lower()

        self.session_messages.setdefault(stored_id, []).append(
            {"role": "user", "content": prompt_text}
        )

        # Simulated Hermes Hindsight Long-term memory behavior (strictly server-side).
        if "remember" in lower and "oat milk" in lower:
            fact = "oat milk in coffee"
            if fact not in self.long_term_memory:
                self.long_term_memory.append(fact)
            reply = "Got it, I will remember that you prefer oat milk in your coffee."
        elif ("what milk" in lower or "coffee" in lower) and "remember" not in lower:
            if any("oat milk" in fact for fact in self.long_term_memory):
                reply = "You prefer oat milk in your coffee."
            else:
                reply = "I do not have a coffee preference saved for you yet."
        else:
            reply = self.default_reply_template.format(prompt=prompt_text)

        self.session_messages[stored_id].append({"role": "assistant", "content": reply})

        await self.send_ws_notification(ws, "status.update", {"session_id": sid, "status": "thinking"})
        await self.send_ws_notification(ws, "message.start", {"session_id": sid})
        await self.send_ws_notification(ws, "message.delta", {"session_id": sid, "delta": reply})
        await self.send_ws_notification(ws, "message.complete", {"session_id": sid, "text": reply})


# ---------------------------------------------------------------------------
# Unit & contract tests: to_live_history
# ---------------------------------------------------------------------------


def test_to_live_history_converts_roles_and_preserves_order() -> None:
    rows = [
        {"role": "system", "content": "Internal system prompt"},
        {"role": "user", "content": "Hello Hermes"},
        {"role": "tool", "content": "{\"temp\": 22}"},
        {"role": "assistant", "content": [{"type": "text", "text": "Hi there!"}]},
        {"role": "user", "text": "How is Lisbon?"},
        {"role": "assistant", "content": "   "},
        {"role": "assistant", "content": "Sunny and 22 degrees."},
    ]

    history = to_live_history(rows)
    assert history == [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Hello Hermes"}],
        },
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Hi there!"}],
        },
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "How is Lisbon?"}],
        },
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Sunny and 22 degrees."}],
        },
    ]
    assert to_live_history(None) == []
    assert to_live_history([]) == []


def test_to_live_history_enforces_max_messages_and_max_chars() -> None:
    rows = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"turn-{i:02d}"}
        for i in range(30)
    ]

    # Message cap keeps the newest 24 turns in chronological order (also verifies positional args).
    capped_msgs = to_live_history(rows, DEFAULT_LIVE_HISTORY_MAX_MESSAGES, DEFAULT_LIVE_HISTORY_MAX_CHARS)
    assert len(capped_msgs) == 24
    assert capped_msgs[0]["content"][0]["text"] == "turn-06"
    assert capped_msgs[-1]["content"][0]["text"] == "turn-29"

    # Character cap keeps newest turns fitting strictly within max_chars.
    # Each "turn-XX" is 7 chars -> max_chars=25 fits 3 turns (21 chars).
    capped_chars = to_live_history(rows, max_messages=24, max_chars=25)
    assert [m["content"][0]["text"] for m in capped_chars] == ["turn-27", "turn-28", "turn-29"]
    total_chars = sum(len(m["content"][0]["text"]) for m in capped_chars)
    assert total_chars <= 25


def test_to_live_history_skips_oversized_turns_with_gap_note() -> None:
    rows = [
        {"role": "user", "content": "Earlier short question"},
        {"role": "assistant", "content": "X" * 500},
        {"role": "user", "content": "Y" * 600},
        {"role": "user", "content": "Follow-up question"},
        {"role": "assistant", "content": "Short answer"},
    ]

    history = to_live_history(rows, max_messages=10, max_chars=120)
    texts = [item["content"][0]["text"] for item in history]

    # Oversized turns skipped with a single collapsed gap note; earlier and later turns preserved.
    assert texts == [
        "Earlier short question",
        OVERSIZED_TURN_GAP_NOTE,
        "Follow-up question",
        "Short answer",
    ]
    assert sum(len(t) for t in texts) <= 120

    # When max_chars is even smaller than the gap note, budget is still strictly enforced.
    tiny = to_live_history([{"role": "assistant", "content": "Z" * 100}], max_chars=10)
    assert tiny == []


# ---------------------------------------------------------------------------
# Unit & contract tests: RoomCoordinator
# ---------------------------------------------------------------------------


def test_room_coordinator_protocol_conformance_and_config_factory() -> None:
    cfg = BridgeConfig(room_inactivity_timeout_s=900.0, voice_context_max_chars=4096)
    coord = RoomCoordinator.from_config(cfg)

    assert isinstance(coord, RoomSessionProvider)
    assert coord.inactivity_timeout_s == 900.0
    assert coord.history_max_chars == 4096
    assert coord.history_max_messages == DEFAULT_LIVE_HISTORY_MAX_MESSAGES

    # Verify RoomState serialization round-trip including Ticket 5 background fields.
    rs = RoomState(
        room_id="office",
        active_session_id="s_active",
        active_last_activity_at=1234.5,
        last_device_id="office-dev",
        background_session_id="s_bg",
        background_last_activity_at=1000.0,
    )
    assert RoomState.from_dict(rs.to_dict()) == rs

    # Verify build_room_context with and without device_id / extra_voice_context.
    handle_no_dev = RoomSessionHandle(
        room_id="office", device_id=None, hermes_session_id="s_active"
    )
    assert coord.build_room_context(handle_no_dev, room_id="office") == "Active Room: office"
    handle_extra = RoomSessionHandle(
        room_id="office",
        device_id="office-dev",
        hermes_session_id="s_active",
        extra_voice_context="Handoff from kitchen.",
    )
    assert coord.build_room_context(handle_extra, room_id="office") == (
        "Active Room: office | Device: office-dev\nHandoff from kitchen."
    )

    with pytest.raises(ValueError, match="inactivity_timeout_s"):
        RoomCoordinator(inactivity_timeout_s=0)
    with pytest.raises(ValueError, match="history_max_messages"):
        RoomCoordinator(history_max_messages=-1)
    with pytest.raises(ValueError, match="history_max_chars"):
        RoomCoordinator(history_max_chars=-5)


async def test_on_activity_refreshes_only_active_session_never_background() -> None:
    clock = FakeClock(start=1_000.0)
    coord = RoomCoordinator(inactivity_timeout_s=1800.0, clock=clock)

    async with _MemoryAwareFakeHermesServer(token="tok") as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        async with HermesClient(cfg) as hermes:
            handle = await coord.resolve_session(hermes, "office", device_id="office-1")

    # Simulate Ticket 5 having placed a displaced session into the room's background slot.
    coord._rooms["office"].background_session_id = "bg_sess_1"
    coord._rooms["office"].background_last_activity_at = 950.0

    # Activity on a non-matching or background session MUST NOT touch active or background timers.
    clock.advance(200.0)  # t = 1200
    await coord.on_activity("office", "bg_sess_1", device_id="office-2")
    await coord.on_activity("office", "unknown_sess", device_id="office-2")

    state_after_mismatch = coord.get_room_state("office")
    assert state_after_mismatch is not None
    assert state_after_mismatch.active_last_activity_at == 1_000.0
    assert state_after_mismatch.background_last_activity_at == 950.0
    assert state_after_mismatch.last_device_id == "office-1"

    # Activity on the matching active session refreshes active timer ONLY, leaving background untouched!
    clock.advance(100.0)  # t = 1300
    await coord.on_activity("office", handle.hermes_session_id, device_id="office-2")

    state_after_match = coord.get_room_state("office")
    assert state_after_match is not None
    assert state_after_match.active_last_activity_at == 1_300.0
    assert state_after_match.background_last_activity_at == 950.0
    assert state_after_match.last_device_id == "office-2"

    # Advance past background expiry (950 + 1800 = 2750) while active is still fresh (1300 + 1800 = 3100).
    clock.now = 2_800.0
    assert coord.is_room_active("office") is True
    assert coord.is_background_active("office") is False


async def test_on_live_connection_ended_preserves_active_session_id() -> None:
    clock = FakeClock(start=5_000.0)
    coord = RoomCoordinator(inactivity_timeout_s=1800.0, clock=clock)

    async with _MemoryAwareFakeHermesServer(token="tok") as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        async with HermesClient(cfg) as hermes:
            handle = await coord.resolve_session(hermes, "kitchen", device_id="k-1")

    clock.advance(45.0)
    await coord.on_live_connection_ended(
        "kitchen", handle.hermes_session_id, reason="client_hangup", delegation_active=False
    )
    st = coord.get_room_state("kitchen")
    assert st is not None
    assert st.active_session_id == handle.stored_session_id
    assert st.active_last_activity_at == 5_045.0

    # Even if a delegation is still active when Live voice connection ends, active_session_id stays.
    clock.advance(15.0)
    await coord.on_live_connection_ended(
        "kitchen", handle.hermes_session_id, reason="client_hangup", delegation_active=True
    )
    st2 = coord.get_room_state("kitchen")
    assert st2 is not None
    assert st2.active_session_id == handle.stored_session_id
    assert st2.active_last_activity_at == 5_060.0


async def test_inactivity_expiry_exact_boundary_and_resume_fallback() -> None:
    clock = FakeClock(start=1_000.0)
    coord = RoomCoordinator(inactivity_timeout_s=1800.0, clock=clock)

    async with _MemoryAwareFakeHermesServer(token="tok") as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        async with HermesClient(cfg) as hermes:
            h1 = await coord.resolve_session(hermes, "kitchen", device_id="k-1")
            assert h1.resumed is False
            assert h1.voice_history == []

            # Just inside window (1799.5 < 1800.0) -> resumes.
            clock.advance(1799.5)
            h2 = await coord.resolve_session(hermes, "kitchen", device_id="k-1")
            assert h2.resumed is True
            assert h2.stored_session_id == h1.stored_session_id

            # Exactly at boundary (elapsed == 1800.0 >= 1800.0) -> expires, detaches, creates fresh.
            clock.advance(1800.0)
            h3 = await coord.resolve_session(hermes, "kitchen", device_id="k-1")
            assert h3.resumed is False
            assert h3.stored_session_id != h1.stored_session_id
            assert h1.hermes_session_id in hermes_srv.detached_ids

            # Simulate Hermes losing the session on its side -> resume fails and falls back cleanly.
            assert h3.stored_session_id is not None
            del hermes_srv.sessions[h3.stored_session_id]
            clock.advance(10.0)
            h4 = await coord.resolve_session(hermes, "kitchen", device_id="k-1")
            assert h4.resumed is False
            assert h4.stored_session_id != h3.stored_session_id


async def test_distinct_runtime_and_stored_session_ids() -> None:
    """RoomCoordinator handles Hermes returning a new runtime session_id distinct from stored_session_id."""
    clock = FakeClock(start=2_000.0)
    coord = RoomCoordinator(inactivity_timeout_s=600.0, clock=clock)

    async with _MemoryAwareFakeHermesServer(token="tok", distinct_runtime_ids=True) as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        async with HermesClient(cfg) as hermes:
            h1 = await coord.resolve_session(hermes, "study", device_id="study-mic")
            assert h1.hermes_session_id != h1.stored_session_id
            assert coord.get_room_state("study").active_session_id == h1.stored_session_id  # type: ignore[union-attr]

            # Activity reported with runtime session_id refreshes active timer.
            clock.advance(100.0)
            await coord.on_activity("study", h1.hermes_session_id, device_id="study-mic")
            assert coord.get_room_state("study").active_last_activity_at == 2_100.0  # type: ignore[union-attr]

            # Resume returns a new runtime session_id for the same stored_session_id.
            clock.advance(100.0)
            h2 = await coord.resolve_session(hermes, "study", device_id="study-mic")
            assert h2.resumed is True
            assert h2.stored_session_id == h1.stored_session_id
            assert h2.hermes_session_id != h1.hermes_session_id

            # Expiry detaches the latest runtime session_id and creates a fresh stored session.
            clock.advance(600.0)
            h3 = await coord.resolve_session(hermes, "study", device_id="study-mic")
            assert h3.resumed is False
            assert h3.stored_session_id != h1.stored_session_id
            assert h2.hermes_session_id in hermes_srv.detached_ids


async def test_json_state_persistence_roundtrip_and_no_transcript_or_audio_leakage(
    tmp_path: Path,
) -> None:
    state_file = tmp_path / "state" / "rooms.json"
    clock = FakeClock(start=50_000.0)
    coord1 = RoomCoordinator(inactivity_timeout_s=1800.0, clock=clock, state_path=state_file)

    async with _MemoryAwareFakeHermesServer(token="tok") as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        async with HermesClient(cfg) as hermes:
            h1 = await coord1.resolve_session(hermes, "kitchen", device_id="k-speaker")
            hermes_srv.session_messages[h1.stored_session_id or h1.hermes_session_id].extend(
                [
                    {"role": "user", "content": "SECRET_TRANSCRIPT_PHRASE"},
                    {"role": "assistant", "content": "SECRET_REPLY_PHRASE"},
                ]
            )
            clock.advance(30.0)
            await coord1.on_live_connection_ended(
                "kitchen", h1.hermes_session_id, reason="client_hangup"
            )

            assert state_file.exists()
            raw_text = state_file.read_text(encoding="utf-8")
            # Persisted file stores ONLY session IDs, room/device identity, and timestamps.
            assert "SECRET_TRANSCRIPT_PHRASE" not in raw_text
            assert "SECRET_REPLY_PHRASE" not in raw_text
            parsed = json.loads(raw_text)
            assert set(parsed["rooms"]["kitchen"].keys()) == {
                "room_id",
                "active_session_id",
                "active_last_activity_at",
                "last_device_id",
                "background_session_id",
                "background_last_activity_at",
            }

            # Restart a brand-new RoomCoordinator from the persisted JSON state.
            clock.advance(120.0)  # Still within 1800s window.
            coord2 = RoomCoordinator(
                inactivity_timeout_s=1800.0, clock=clock, state_path=state_file
            )
            reloaded = coord2.get_room_state("kitchen")
            assert reloaded is not None
            assert reloaded.active_session_id == h1.stored_session_id
            assert reloaded.last_device_id == "k-speaker"

            h2 = await coord2.resolve_session(hermes, "kitchen", device_id="k-speaker")
            assert h2.resumed is True
            assert h2.stored_session_id == h1.stored_session_id
            assert len(h2.voice_history) == 2

    # Corrupt JSON state file degrades gracefully to empty state without crashing.
    corrupt_file = tmp_path / "corrupt.json"
    corrupt_file.write_text("{not valid json", encoding="utf-8")
    coord3 = RoomCoordinator(inactivity_timeout_s=1800.0, clock=clock, state_path=corrupt_file)
    assert coord3.list_active_rooms(include_expired=True) == []


async def test_inspection_methods_get_room_state_and_list_active_rooms() -> None:
    clock = FakeClock(start=100.0)
    coord = RoomCoordinator(inactivity_timeout_s=500.0, clock=clock)

    async with _MemoryAwareFakeHermesServer(token="tok") as hermes_srv:
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="tok")
        async with HermesClient(cfg) as hermes:
            await coord.resolve_session(hermes, "kitchen", device_id="k-1")
            clock.advance(300.0)
            await coord.resolve_session(hermes, "office", device_id="o-1")

    # Mutating returned defensive copy does NOT mutate internal state.
    kitchen_copy = coord.get_room_state("kitchen")
    assert kitchen_copy is not None
    kitchen_copy.active_session_id = "mutated"
    assert coord.get_room_state("kitchen").active_session_id != "mutated"  # type: ignore[union-attr]

    # At t=400 both kitchen (age 300) and office (age 0) are active.
    assert [r.room_id for r in coord.list_active_rooms()] == ["kitchen", "office"]

    # Advance 250s -> t=650: kitchen expired (age 550 >= 500), office still active (age 250 < 500).
    clock.advance(250.0)
    assert [r.room_id for r in coord.list_active_rooms()] == ["office"]
    assert [r.room_id for r in coord.list_active_rooms(include_expired=True)] == [
        "kitchen",
        "office",
    ]


# ---------------------------------------------------------------------------
# End-to-end protocol-seam tests: BridgeServer + VoiceCoordinator + RoomCoordinator
# + FakeHermesServer + LoopbackGptLivePeer + SimulatedRoomClient
# ---------------------------------------------------------------------------


async def test_e2e_reconnect_within_inactivity_window_resumes_same_session_and_seeds_gpt_live_history() -> None:
    """Wake -> talk -> hangup -> reconnect within inactivity window resumes exact stored_session_id
    and seeds prior transcript messages into GPT-Live's initial history payload.
    """
    clock = FakeClock(start=10_000.0)
    rooms = RoomCoordinator(inactivity_timeout_s=1800.0, clock=clock)

    async with _MemoryAwareFakeHermesServer(
        token="cont-tok",
        auto_trigger_delegation=False,
    ) as hermes_srv:
        hermes_srv.default_reply_template = "Acknowledged: {prompt}."
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="cont-tok",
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
            # Connection 1: wake -> talk -> reply -> hangup.
            async with SimulatedRoomClient(
                bridge.base_url, "kitchen", device_id="kitchen-speaker-1"
            ) as client1:
                await client1.wake()
                await client1.wait_for_state("listening")
                peer1 = hermes_srv.last_peer
                assert peer1 is not None

                peer1.emit_transcript_and_delegation(
                    ["Add sourdough bread to my shopping list"], delegation_id="del_1"
                )
                await client1.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Add sourdough bread to my shopping list" in f.get("text", ""),
                )

                await client1.hangup()
                await client1.wait_for_control("session_ended")

            # Advance clock 10 minutes (< 30 minute inactivity window).
            clock.advance(600.0)

            # Connection 2 in the same room (from a second speaker in the room).
            async with SimulatedRoomClient(
                bridge.base_url, "kitchen", device_id="kitchen-speaker-2"
            ) as client2:
                await client2.wake()
                await client2.wait_for_state("listening")
                peer2 = hermes_srv.last_peer
                assert peer2 is not None and peer2 is not peer1

                peer2.emit_transcript_and_delegation(
                    ["Also add olive oil"], delegation_id="del_2"
                )
                await client2.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Also add olive oil" in f.get("text", ""),
                )

                await client2.hangup()
                await client2.wait_for_control("session_ended")

        # Verify RPC sequence: ONE session.create, ONE session.resume (same stored_session_id), ZERO detach.
        create_calls = [p for m, p in hermes_srv.ws_rpc_calls if m == "session.create"]
        resume_calls = [p for m, p in hermes_srv.ws_rpc_calls if m == "session.resume"]
        detach_calls = [p for m, p in hermes_srv.ws_rpc_calls if m == "session.detach"]

        assert len(create_calls) == 1
        assert len(resume_calls) == 1
        assert len(detach_calls) == 0

        assert len(hermes_srv.submitted_prompts) == 2
        first_sid = hermes_srv.submitted_prompts[0]["stored_session_id"]
        second_sid = hermes_srv.submitted_prompts[1]["stored_session_id"]
        assert first_sid == second_sid
        assert resume_calls[0]["session_id"] == first_sid

        # Verify GPT-Live POST /api/audio/voice-live/session history payloads.
        assert len(hermes_srv.session_requests) == 2
        first_history = hermes_srv.session_requests[0].history
        second_history = hermes_srv.session_requests[1].history
        assert first_history is not None and second_history is not None

        # First live voice connection had only the developer persona item.
        assert len(first_history) == 1
        assert first_history[0]["role"] == "developer"

        # Resumed live voice connection received developer persona + Turn 1 user & assistant turns!
        assert len(second_history) == 3
        assert second_history[0]["role"] == "developer"
        assert "Room: kitchen" in second_history[0]["content"][0]["text"]
        assert "Device: kitchen-speaker-2" in second_history[0]["content"][0]["text"]

        assert second_history[1] == {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Add sourdough bread to my shopping list"}],
        }
        assert second_history[2] == {
            "type": "message",
            "role": "assistant",
            "content": [
                {
                    "type": "output_text",
                    "text": "Acknowledged: Add sourdough bread to my shopping list.",
                }
            ],
        }


async def test_e2e_inactivity_expiry_detaches_starts_fresh_thread_and_preserves_hindsight_long_term_memory() -> None:
    """After inactivity expiry, reconnect detaches the expired session, starts a fresh Hermes
    session with empty prior transcript in GPT-Live history, preserves old Hermes chat history,
    and recalls a retained fact via Hermes's simulated Hindsight Long-term memory.
    """
    clock = FakeClock(start=20_000.0)
    rooms = RoomCoordinator(inactivity_timeout_s=1800.0, clock=clock)

    async with _MemoryAwareFakeHermesServer(
        token="mem-tok",
        auto_trigger_delegation=False,
    ) as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="mem-tok",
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
            # Connection 1: user shares a preference retained in Hermes Long-term memory.
            async with SimulatedRoomClient(
                bridge.base_url, "kitchen", device_id="kitchen-speaker-1"
            ) as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer1 = hermes_srv.last_peer
                assert peer1 is not None

                peer1.emit_transcript_and_delegation(
                    ["Remember that I prefer oat milk in my coffee"], delegation_id="del_mem_1"
                )
                await client.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "oat milk" in f.get("text", "").lower(),
                )
                await client.hangup()
                await client.wait_for_control("session_ended")

                # Advance clock past the 30-minute inactivity window.
                clock.advance(1805.0)

                # Connection 2: fresh Room conversation after expiry.
                idx_before_wake2 = len(client.all_control_frames)
                await client.wake()
                await client.wait_for_state("listening", start_index=idx_before_wake2)
                peer2 = hermes_srv.last_peer
                assert peer2 is not None and peer2 is not peer1

                peer2.emit_transcript_and_delegation(
                    ["What milk do I prefer in my coffee?"], delegation_id="del_mem_2"
                )
                recalled_frame = await client.wait_for_control(
                    "transcript",
                    start_index=idx_before_wake2,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "oat milk" in f.get("text", "").lower(),
                )
                assert "oat milk" in recalled_frame["text"].lower()

                await client.hangup()
                await client.wait_for_control("session_ended", start_index=idx_before_wake2)

        # Verify two distinct Hermes sessions were created and the expired one was detached.
        assert len(hermes_srv.submitted_prompts) == 2
        session_1_id = hermes_srv.submitted_prompts[0]["stored_session_id"]
        session_2_id = hermes_srv.submitted_prompts[1]["stored_session_id"]
        assert session_1_id != session_2_id
        assert session_1_id in hermes_srv.detached_ids

        # Fresh connection sent ZERO prior transcript messages to GPT-Live (developer item only).
        assert len(hermes_srv.session_requests) == 2
        fresh_history = hermes_srv.session_requests[1].history
        assert fresh_history is not None
        assert len(fresh_history) == 1
        assert fresh_history[0]["role"] == "developer"
        non_dev_items = [item for item in fresh_history if item.get("role") != "developer"]
        assert non_dev_items == []

        # Expiry NEVER deleted the old Hermes session's chat history or Long-term memory.
        assert session_1_id in hermes_srv.sessions
        assert len(hermes_srv.session_messages[session_1_id]) == 2
        assert "oat milk" in hermes_srv.session_messages[session_1_id][0]["content"].lower()
        assert len(hermes_srv.long_term_memory) == 1

        # Fresh Hermes session recalled the fact from Long-term memory without inheriting old transcript.
        session_2_transcript = hermes_srv.session_messages[session_2_id]
        assert len(session_2_transcript) == 2
        assert session_2_transcript[0]["content"] == "What milk do I prefer in my coffee?"
        assert "oat milk" in session_2_transcript[1]["content"].lower()
        assert all("Remember that I prefer" not in m["content"] for m in session_2_transcript)


async def test_e2e_room_and_device_identity_delivered_to_both_gpt_live_and_hermes_every_turn() -> None:
    """Room name and device identity ride in BOTH GPT-Live developer context AND Hermes
    prompt.submit voice_context on every turn.
    """
    clock = FakeClock(start=30_000.0)
    rooms = RoomCoordinator(inactivity_timeout_s=1800.0, clock=clock)

    async with _MemoryAwareFakeHermesServer(
        token="ctx-tok",
        auto_trigger_delegation=False,
    ) as hermes_srv:
        hermes_srv.default_reply_template = "Done: {prompt}."
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="ctx-tok")
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            room_provider=rooms,
            delegation_settle_s=0.04,
            delegation_hold_max_s=0.2,
        ) as bridge:
            async with SimulatedRoomClient(
                bridge.base_url, "living-room", device_id="lr-speaker-north"
            ) as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None

                # Turn 1
                peer.emit_transcript_and_delegation(["Turn on the lamp"], delegation_id="del_ctx_1")
                await client.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Turn on the lamp" in f.get("text", ""),
                )

                # Turn 2 in the same Live voice connection
                idx_after_t1 = len(client.all_control_frames)
                peer.emit_transcript_and_delegation(["Dim it to fifty percent"], delegation_id="del_ctx_2")
                await client.wait_for_control(
                    "transcript",
                    start_index=idx_after_t1,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Dim it to fifty percent" in f.get("text", ""),
                )

                await client.hangup()
                await client.wait_for_control("session_ended")

        # GPT-Live developer context carries room and device identity.
        assert len(hermes_srv.session_requests) == 1
        dev_item = hermes_srv.session_requests[0].history[0]  # type: ignore[index]
        assert dev_item["role"] == "developer"
        dev_text = dev_item["content"][0]["text"]
        assert "Room: living-room" in dev_text
        assert "Device: lr-speaker-north" in dev_text

        # Every Hermes prompt.submit carries room and device identity in voice_context (and omits forbidden 'metadata').
        assert len(hermes_srv.submitted_prompts) == 2
        for submitted in hermes_srv.submitted_prompts:
            assert "Room: living-room" in submitted["voice_context"]
            assert "Device: lr-speaker-north" in submitted["voice_context"]
            assert "metadata" not in submitted
            assert isinstance(submitted.get("submission_id"), str) and submitted["submission_id"]


async def test_e2e_independent_room_inactivity_windows_across_two_rooms() -> None:
    """Two rooms keep independent Room conversations and independent inactivity windows."""
    clock = FakeClock(start=40_000.0)
    rooms = RoomCoordinator(inactivity_timeout_s=1800.0, clock=clock)

    async with _MemoryAwareFakeHermesServer(
        token="two-room-tok",
        auto_trigger_delegation=False,
    ) as hermes_srv:
        hermes_srv.default_reply_template = "OK: {prompt}."
        cfg = BridgeConfig(hermes_base_url=hermes_srv.base_url, hermes_session_token="two-room-tok")
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            room_provider=rooms,
            delegation_settle_s=0.04,
            delegation_hold_max_s=0.2,
        ) as bridge:
            async with (
                SimulatedRoomClient(bridge.base_url, "kitchen", device_id="k-dev") as kitchen,
                SimulatedRoomClient(bridge.base_url, "office", device_id="o-dev") as office,
            ):
                # t = 40_000: kitchen opens conversation 1 and hangs up.
                await kitchen.wake()
                await kitchen.wait_for_state("listening")
                assert hermes_srv.last_peer is not None
                hermes_srv.last_peer.emit_transcript_and_delegation(
                    ["Kitchen note one"], delegation_id="del_k1"
                )
                await kitchen.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Kitchen note one" in f.get("text", ""),
                )
                await kitchen.hangup()
                await kitchen.wait_for_control("session_ended")
                kitchen_s1 = rooms.get_room_state("kitchen").active_session_id  # type: ignore[union-attr]

                # t = 41_000 (+1000s): office opens conversation 1 and hangs up.
                clock.advance(1000.0)
                await office.wake()
                await office.wait_for_state("listening")
                assert hermes_srv.last_peer is not None
                hermes_srv.last_peer.emit_transcript_and_delegation(
                    ["Office note one"], delegation_id="del_o1"
                )
                await office.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Office note one" in f.get("text", ""),
                )
                await office.hangup()
                await office.wait_for_control("session_ended")
                office_s1 = rooms.get_room_state("office").active_session_id  # type: ignore[union-attr]
                assert kitchen_s1 != office_s1

                # t = 41_900 (+900s): kitchen expired (1900 >= 1800), office still active (900 < 1800).
                clock.advance(900.0)

                # Office resumes its existing session.
                idx_o = len(office.all_control_frames)
                await office.wake()
                await office.wait_for_state("listening", start_index=idx_o)
                assert rooms.get_room_state("office").active_session_id == office_s1  # type: ignore[union-attr]
                await office.hangup()
                await office.wait_for_control("session_ended", start_index=idx_o)

                # Kitchen expired -> detached & starts a fresh session.
                idx_k = len(kitchen.all_control_frames)
                await kitchen.wake()
                await kitchen.wait_for_state("listening", start_index=idx_k)
                kitchen_s2 = rooms.get_room_state("kitchen").active_session_id  # type: ignore[union-attr]
                assert kitchen_s2 != kitchen_s1
                assert kitchen_s1 in hermes_srv.detached_ids
                await kitchen.hangup()
                await kitchen.wait_for_control("session_ended", start_index=idx_k)


def test_no_hindsight_imports_or_separate_memory_store_in_bridge_code() -> None:
    """Bridge code must have zero Hindsight client imports and no separate memory store."""
    src_root = Path(__file__).resolve().parent.parent / "src" / "hermes_voice_bridge"
    assert src_root.is_dir()

    forbidden_modules = {"hindsight", "hindsight_client", "mem0", "chromadb", "qdrant_client"}
    py_files = sorted(src_root.rglob("*.py"))
    assert py_files

    for py_file in py_files:
        assert "hindsight" not in py_file.stem.lower()
        assert "memory_store" not in py_file.stem.lower()

        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top_pkg = alias.name.split(".")[0].lower()
                    assert top_pkg not in forbidden_modules, (
                        f"Forbidden memory/Hindsight import {alias.name!r} in {py_file}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                top_pkg = node.module.split(".")[0].lower()
                assert top_pkg not in forbidden_modules, (
                    f"Forbidden memory/Hindsight import from {node.module!r} in {py_file}"
                )
