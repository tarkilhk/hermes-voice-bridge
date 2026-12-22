"""End-to-end protocol-seam tests for Ticket 3 slow-delegation resilience,
playback-aware silence hangup, natural-language farewells, and voice Approvals/Clarify.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from aiohttp import web

from hermes_voice_bridge.app import BridgeServer
from hermes_voice_bridge.config import BridgeConfig
from hermes_voice_bridge.coordinator.resilience import VoiceResiliencePolicy
from tests.harness.fake_hermes import FakeHermesServer, FakeSessionState
from tests.harness.room_client import SimulatedRoomClient


def _commentary_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        ev
        for ev in events
        if ev.get("type") in ("delegation.context.append", "session.context.append")
        and ev.get("channel") == "commentary"
    ]


def _speakable_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        ev
        for ev in events
        if ev.get("type") in ("delegation.context.append", "session.context.append")
        and ev.get("channel") == "speakable"
    ]


def _extract_event_text(event: dict[str, Any]) -> str:
    content = event.get("content")
    if not isinstance(content, list):
        return ""
    return "".join(
        item.get("text", "")
        for item in content
        if isinstance(item, dict) and isinstance(item.get("text"), str)
    )


async def test_slow_delegation_outlasts_silence_timeout_emits_progress_and_hangs_up_after_playback() -> None:
    """Slow tool call (0.8s) outlasts silence_timeout_s (0.3s), emits quiet progress commentary,
    speaks final answer, and starts the silence hangup timer ONLY after playback_done.
    """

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
            {"session_id": sid, "tool": "forecast_fetch", "summary": "fetching extended forecast"},
        )
        await asyncio.sleep(0.35)
        await server.send_ws_notification(
            ws,
            "tool.progress",
            {"session_id": sid, "tool": "forecast_fetch", "message": "comparing coastal stations"},
        )
        await asyncio.sleep(0.45)
        await server.send_ws_notification(
            ws, "tool.complete", {"session_id": sid, "tool": "forecast_fetch"}
        )
        await server.send_ws_notification(
            ws,
            "message.complete",
            {"session_id": sid, "text": "Rain is expected around seven tonight."},
        )

    async with FakeHermesServer(token="slow-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.prompt_behavior = slow_tool_prompt
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="slow-tok",
            silence_timeout_s=0.3,
        )
        policy = VoiceResiliencePolicy(
            config=cfg,
            first_progress_s=0.18,
            progress_interval_s=0.2,
            user_active_s=0.05,
            quiet_after_mouth_s=0.05,
            quiet_after_user_s=0.06,
            progress_poll_interval_s=0.02,
        )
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
                    ["Will it rain tonight?"], delegation_id="del_slow"
                )
                await client.wait_for_state("thinking")

                # Wait for at least one quiet progress commentary to be emitted during the 0.8s tool call.
                for _ in range(40):
                    if _commentary_events(peer.received_events):
                        break
                    await asyncio.sleep(0.02)

                commentaries = _commentary_events(peer.received_events)
                assert len(commentaries) >= 1
                assert commentaries[0].get("delegation_item_id") == "del_slow"
                assert "still working" in _extract_event_text(commentaries[0]).lower()

                # Simulate playback_done for a progress update while delegation is still active:
                # progress updates MUST NEVER start the silence hangup timer.
                await client.playback_done()

                # Final answer arrives after ~0.8s (well past silence_timeout_s=0.3s) without hangup!
                await client.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Rain is expected around seven tonight." in f.get("text", ""),
                    timeout_s=5.0,
                )
                assert client.session_ended_events == []
                assert bridge.coordinator.active_room_id == "kitchen"

                # Wait longer than silence_timeout_s BEFORE sending playback_done:
                # silence timer MUST NOT start while speaker is still playing!
                await asyncio.sleep(0.45)
                assert client.session_ended_events == []
                assert bridge.coordinator.active_room_id == "kitchen"

                # Now playback finishes -> silence timer starts and hangs up after ~0.3s.
                t_playback_done = time.monotonic()
                await client.playback_done()
                ended = await client.wait_for_control("session_ended", timeout_s=3.0)
                elapsed = time.monotonic() - t_playback_done
                assert ended["reason"] == "silence_timeout"
                assert elapsed >= 0.25
                assert client.current_state == "idle"


async def test_silence_timer_cancelled_by_user_speech_and_barge_in() -> None:
    """User speech cancels a running post-playback silence timer."""
    async with FakeHermesServer(token="sil-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.oneshot_behavior = lambda params: {"text": json.dumps({"farewell": False})}
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="sil-tok",
            silence_timeout_s=0.35,
        )
        policy = VoiceResiliencePolicy(
            config=cfg,
            farewell_settle_s=0.1,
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

                peer.emit_transcript_and_delegation(["What time is it?"], delegation_id="del_1")
                await client.wait_for_state("speaking")
                await client.playback_done()

                # Speak before 0.35s expires -> cancels silence timer.
                await asyncio.sleep(0.15)
                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "in_keep", "text": "Wait one second"},
                        "start_ms": 0,
                        "end_ms": 200,
                    }
                )
                await asyncio.sleep(0.35)
                assert client.session_ended_events == []
                assert bridge.coordinator.active_room_id == "office"

                await client.hangup()
                await client.wait_for_control("session_ended")


async def test_natural_language_farewell_hangs_up_after_goodbye_playback_without_keywords() -> None:
    """Natural-language farewell (classified via stateless llm.oneshot, no hardcoded keywords)
    waits for goodbye playback_done and then hangs up with reason='user_farewell'.
    """

    def farewell_oneshot(params: dict[str, Any]) -> dict[str, Any]:
        prompt = str(params.get("input") or params.get("prompt") or "")
        # Use an unconventional farewell phrasing that has zero standard keywords like "bye/goodbye/hang up".
        if "we're all set for the evening" in prompt.lower():
            return {"text": json.dumps({"farewell": True})}
        return {"text": json.dumps({"farewell": False})}

    async with FakeHermesServer(token="bye-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.oneshot_behavior = farewell_oneshot
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="bye-tok",
            silence_timeout_s=5.0,
        )
        policy = VoiceResiliencePolicy(
            config=cfg,
            farewell_settle_s=0.1,
            farewell_fallback_hangup_s=2.0,
        )
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            resilience_policy=policy,
            delegation_settle_s=0.05,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen") as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None

                # Non-delegated user utterance (no delegation.created) with no hardcoded farewell word.
                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "in_bye", "text": "We're all set for the evening, thanks!"},
                        "start_ms": 0,
                        "end_ms": 400,
                    }
                )
                # Voice replies conversationally with a goodbye.
                peer.send_wire_event(
                    {
                        "type": "output_transcript.added",
                        "item": {"id": "out_bye", "text": "Have a restful night!"},
                        "start_ms": 500,
                        "end_ms": 900,
                    }
                )
                await client.wait_for_state("speaking")

                # Wait briefly for llm.oneshot to classify -> MUST NOT hang up before playback_done!
                for _ in range(40):
                    if hermes_srv.oneshot_calls:
                        break
                    await asyncio.sleep(0.01)
                assert len(hermes_srv.oneshot_calls) == 1
                await asyncio.sleep(0.1)
                assert client.session_ended_events == []
                assert bridge.coordinator.active_room_id == "kitchen"

                # Speaker finishes playing goodbye -> immediate hangup with reason="user_farewell".
                await client.playback_done()
                ended = await client.wait_for_control("session_ended", timeout_s=3.0)
                assert ended["reason"] == "user_farewell"
                assert client.current_state == "idle"
                # Zero delegated prompts were submitted for the conversational farewell.
                assert hermes_srv.submitted_prompts == []


async def test_natural_language_farewell_silent_goodbye_uses_fallback_timer() -> None:
    """If the Voice never speaks a goodbye after a farewell, the bounded fallback timer hangs up."""
    async with FakeHermesServer(token="sbye-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.oneshot_behavior = lambda params: {"text": json.dumps({"farewell": True})}
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="sbye-tok",
            silence_timeout_s=5.0,
        )
        policy = VoiceResiliencePolicy(
            config=cfg,
            farewell_settle_s=0.06,
            farewell_fallback_hangup_s=0.2,
        )
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            resilience_policy=policy,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen") as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None

                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "in_sbye", "text": "Talk later"},
                        "start_ms": 0,
                        "end_ms": 200,
                    }
                )
                ended = await client.wait_for_control("session_ended", timeout_s=3.0)
                assert ended["reason"] == "user_farewell"
                assert len(hermes_srv.oneshot_calls) == 1


async def test_spoken_approval_approve_and_deny_via_oneshot() -> None:
    """Spoken Approval ('yes go ahead' -> approves, 'no don't run that' -> denies)
    speaks question once, intercepts reply without launching a new prompt, and calls approval.respond.
    """
    decisions_seen: list[dict[str, Any]] = []

    async def approval_prompt(
        server: FakeHermesServer,
        ws: web.WebSocketResponse,
        state: FakeSessionState,
        prompt_record: dict[str, Any],
    ) -> None:
        sid = state.session_id
        decision = await server.send_server_request(
            ws,
            "approval",
            {
                "session_id": sid,
                "prompt": "Delete temporary cache files?",
                "choices": ["once", "session", "always", "deny"],
            },
            timeout_s=10.0,
        )
        decisions_seen.append(decision)
        reply = (
            "Cache files deleted."
            if decision.get("approved") is True
            else "Okay, I cancelled deleting the cache files."
        )
        await server.send_ws_notification(
            ws, "message.complete", {"session_id": sid, "text": reply}
        )

    def approval_oneshot(params: dict[str, Any]) -> dict[str, Any]:
        prompt = str(params.get("input") or params.get("prompt") or "").lower()
        if "yes go ahead" in prompt:
            return {"text": json.dumps({"decision": "once"})}
        if "no don't run that" in prompt:
            return {"text": json.dumps({"decision": "deny"})}
        return {"text": json.dumps({"decision": "ambiguous"})}

    async with FakeHermesServer(token="app-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.prompt_behavior = approval_prompt
        hermes_srv.oneshot_behavior = approval_oneshot
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="app-tok",
            silence_timeout_s=5.0,
        )
        policy = VoiceResiliencePolicy(config=cfg)
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            resilience_policy=policy,
            delegation_settle_s=0.04,
            aside_settle_s=0.04,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "office") as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None

                # --- Case 1: User approves naturally ("yes go ahead") ---
                peer.emit_transcript_and_delegation(
                    ["Clean up the temporary cache"], delegation_id="del_app_1"
                )
                await client.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Delete temporary cache files?" in f.get("text", ""),
                    timeout_s=5.0,
                )
                idx = len(client.all_control_frames)
                await client.playback_done()
                await client.wait_for_state("listening", start_index=idx)

                # User replies without delegation.created (aside path intercepted!).
                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "in_yes", "text": "Yes go ahead"},
                        "start_ms": 0,
                        "end_ms": 200,
                    }
                )
                await client.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Cache files deleted." in f.get("text", ""),
                    timeout_s=5.0,
                )
                await client.playback_done()

                assert len(hermes_srv.approval_responses) == 1
                assert hermes_srv.approval_responses[0]["approved"] is True
                assert hermes_srv.approval_responses[0]["reason"] == "once"
                # Must NOT have launched a second prompt.submit or session.steer for "Yes go ahead".
                assert len(hermes_srv.submitted_prompts) == 1
                assert hermes_srv.control_calls == []

                # --- Case 2: User denies naturally ("no don't run that") even with delegation.created ---
                peer.emit_transcript_and_delegation(
                    ["Clean up cache again"], delegation_id="del_app_2"
                )
                idx2 = len(client.all_control_frames)
                await client.wait_for_control(
                    "transcript",
                    start_index=idx2,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Delete temporary cache files?" in f.get("text", ""),
                    timeout_s=5.0,
                )
                idx3 = len(client.all_control_frames)
                await client.playback_done()
                await client.wait_for_state("listening", start_index=idx3)

                # Emit reply WITH delegation.created -> on_utterance_settled MUST consume it.
                peer.emit_transcript_and_delegation(
                    ["No don't run that"], delegation_id="del_app_reply"
                )
                await client.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "cancelled deleting" in f.get("text", ""),
                    timeout_s=5.0,
                )
                assert len(hermes_srv.approval_responses) == 2
                assert hermes_srv.approval_responses[1]["approved"] is False
                assert hermes_srv.approval_responses[1]["reason"] == "deny"
                assert len(hermes_srv.submitted_prompts) == 2
                assert hermes_srv.control_calls == []

                await client.hangup()
                await client.wait_for_control("session_ended")


async def test_approval_ambiguous_reply_and_silence_timeout_never_approve() -> None:
    """Ambiguous spoken reply asks to clarify and NEVER approves; subsequent silence timeout
    closes the voice connection ONLY without approving or interrupting Hermes.
    """
    approval_sent = asyncio.Event()

    async def open_approval_prompt(
        server: FakeHermesServer,
        ws: web.WebSocketResponse,
        state: FakeSessionState,
        prompt_record: dict[str, Any],
    ) -> None:
        sid = state.session_id
        approval_sent.set()
        try:
            await server.send_server_request(
                ws,
                "approval",
                {
                    "session_id": sid,
                    "prompt": "Send email to the whole team?",
                    "choices": ["once", "session", "always", "deny"],
                },
                timeout_s=30.0,
            )
        except asyncio.CancelledError:
            return

    async with FakeHermesServer(token="amb-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.prompt_behavior = open_approval_prompt
        hermes_srv.oneshot_behavior = lambda params: {
            "text": json.dumps({"decision": "ambiguous"})
        }
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="amb-tok",
            silence_timeout_s=0.35,
        )
        policy = VoiceResiliencePolicy(config=cfg)
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            resilience_policy=policy,
            delegation_settle_s=0.04,
            aside_settle_s=0.04,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen") as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None

                peer.emit_transcript_and_delegation(
                    ["Send the team update email"], delegation_id="del_email"
                )
                await asyncio.wait_for(approval_sent.wait(), timeout=5.0)
                await client.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Send email to the whole team?" in f.get("text", ""),
                    timeout_s=5.0,
                )
                idx = len(client.all_control_frames)
                await client.playback_done()
                await client.wait_for_state("listening", start_index=idx)

                # User gives an ambiguous reply -> NEVER approves, asks to clarify!
                idx_before_amb = len(client.all_control_frames)
                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "in_amb", "text": "Hmm maybe I'm not sure"},
                        "start_ms": 0,
                        "end_ms": 300,
                    }
                )
                await client.wait_for_control(
                    "transcript",
                    start_index=idx_before_amb,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "clear decision" in f.get("text", "").lower(),
                    timeout_s=5.0,
                )
                assert hermes_srv.approval_responses == []

                # Speaker finishes playing the clarification prompt -> silence timer starts ->
                # user stays silent -> closes ONLY the voice connection, NEVER approves!
                await client.playback_done()
                ended = await client.wait_for_control("session_ended", timeout_s=3.0)
                assert ended["reason"] == "silence_timeout"
                assert client.current_state == "idle"
                assert hermes_srv.approval_responses == []
                assert hermes_srv.control_calls == []


async def test_spoken_clarify_answered_naturally_via_oneshot() -> None:
    """Spoken Clarify question is spoken once, answered naturally via llm.oneshot,
    and submitted via clarify.respond without launching a new prompt.
    """
    clarify_result: list[dict[str, Any]] = []

    async def clarify_prompt(
        server: FakeHermesServer,
        ws: web.WebSocketResponse,
        state: FakeSessionState,
        prompt_record: dict[str, Any],
    ) -> None:
        sid = state.session_id
        answer = await server.send_server_request(
            ws,
            "clarify",
            {
                "session_id": sid,
                "questions": [
                    {
                        "id": "env",
                        "question": "Which environment should I check?",
                        "choices": ["staging", "production"],
                    }
                ],
            },
            timeout_s=10.0,
        )
        clarify_result.append(answer)
        await server.send_ws_notification(
            ws,
            "message.complete",
            {"session_id": sid, "text": "Staging is healthy."},
        )

    def clarify_oneshot(params: dict[str, Any]) -> dict[str, Any]:
        return {"text": json.dumps({"resolved": True, "answers": {"env": "staging"}})}

    async with FakeHermesServer(token="clr-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.prompt_behavior = clarify_prompt
        hermes_srv.oneshot_behavior = clarify_oneshot
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="clr-tok",
            silence_timeout_s=5.0,
        )
        policy = VoiceResiliencePolicy(config=cfg)
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            resilience_policy=policy,
            delegation_settle_s=0.04,
            aside_settle_s=0.04,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "office") as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None

                peer.emit_transcript_and_delegation(
                    ["Check the deployment health"], delegation_id="del_clr"
                )
                await client.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Which environment should I check?" in f.get("text", ""),
                    timeout_s=5.0,
                )
                idx = len(client.all_control_frames)
                await client.playback_done()
                await client.wait_for_state("listening", start_index=idx)

                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "in_clr", "text": "Check the staging one please"},
                        "start_ms": 0,
                        "end_ms": 250,
                    }
                )
                await client.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Staging is healthy." in f.get("text", ""),
                    timeout_s=5.0,
                )

                assert len(hermes_srv.clarify_responses) == 1
                parsed_resp = json.loads(hermes_srv.clarify_responses[0]["response"])
                assert parsed_resp == {"env": "staging"}
                assert len(hermes_srv.submitted_prompts) == 1
                assert hermes_srv.control_calls == []

                await client.hangup()
                await client.wait_for_control("session_ended")


async def test_hangup_during_active_delegation_never_interrupts_hermes() -> None:
    """Hanging up while a slow Delegation is running cleans up timers/tasks and NEVER calls
    session.interrupt on Hermes (Hermes finishes in the original thread).
    """
    prompt_started = asyncio.Event()
    finish_delegation = asyncio.Event()
    hermes_completed = asyncio.Event()

    async def background_prompt(
        server: FakeHermesServer,
        ws: web.WebSocketResponse,
        state: FakeSessionState,
        prompt_record: dict[str, Any],
    ) -> None:
        sid = state.session_id
        prompt_started.set()
        await server.send_ws_notification(
            ws, "tool.start", {"session_id": sid, "tool": "deep_report"}
        )
        await finish_delegation.wait()
        await server.send_ws_notification(
            ws, "message.complete", {"session_id": sid, "text": "Report saved to thread."}
        )
        hermes_completed.set()

    async with FakeHermesServer(token="nocancel-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.prompt_behavior = background_prompt
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="nocancel-tok",
            silence_timeout_s=0.3,
        )
        policy = VoiceResiliencePolicy(
            config=cfg,
            first_progress_s=0.1,
            progress_interval_s=0.2,
            progress_poll_interval_s=0.02,
        )
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            resilience_policy=policy,
            delegation_settle_s=0.04,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen") as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None

                peer.emit_transcript_and_delegation(
                    ["Generate the monthly report"], delegation_id="del_report"
                )
                await asyncio.wait_for(prompt_started.wait(), timeout=5.0)
                await client.wait_for_state("thinking")

                # User hangs up mid-delegation.
                await client.hangup()
                ended = await client.wait_for_control("session_ended", timeout_s=5.0)
                assert ended["reason"] == "client_hangup"
                assert client.current_state == "idle"

                # Hermes MUST NEVER receive session.interrupt on hangup!
                assert not any(
                    method == "session.interrupt" for method, _ in hermes_srv.control_calls
                )

                # Hermes still finishes its delegated work cleanly in the background.
                finish_delegation.set()
                await asyncio.wait_for(hermes_completed.wait(), timeout=5.0)
                assert not any(
                    method == "session.interrupt" for method, _ in hermes_srv.control_calls
                )


async def test_held_tool_note_not_sent_while_idle_delivered_when_user_speaks() -> None:
    """Tool notes received during a delegation are held quietly until user starts speaking
    (not sent unprompted before ProgressCadence fires).
    """
    tool_started = asyncio.Event()
    finish_turn = asyncio.Event()

    async def slow_prompt(
        server: FakeHermesServer,
        ws: web.WebSocketResponse,
        state: FakeSessionState,
        prompt_record: dict[str, Any],
    ) -> None:
        sid = state.session_id
        await server.send_ws_notification(
            ws, "tool.start", {"session_id": sid, "tool": "calendar_sync"}
        )
        tool_started.set()
        await finish_turn.wait()
        await server.send_ws_notification(
            ws, "message.complete", {"session_id": sid, "text": "Calendar synced."}
        )

    async with FakeHermesServer(token="hold-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.prompt_behavior = slow_prompt
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="hold-tok",
            silence_timeout_s=5.0,
        )
        # Long first_progress_s so ProgressCadence will not fire during this test.
        policy = VoiceResiliencePolicy(
            config=cfg,
            first_progress_s=60.0,
            progress_interval_s=60.0,
        )
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            resilience_policy=policy,
            delegation_settle_s=0.04,
            aside_settle_s=0.5,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "office") as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None

                peer.emit_transcript_and_delegation(
                    ["Sync my calendar"], delegation_id="del_cal"
                )
                await asyncio.wait_for(tool_started.wait(), timeout=5.0)
                await asyncio.sleep(0.15)

                # Tool note MUST be held quietly — zero unprompted commentary sent!
                assert _commentary_events(peer.received_events) == []

                # User begins speaking -> held note is delivered quietly as commentary!
                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "in_ask", "text": "How is it going?"},
                        "start_ms": 0,
                        "end_ms": 200,
                    }
                )
                for _ in range(40):
                    if _commentary_events(peer.received_events):
                        break
                    await asyncio.sleep(0.02)

                commentaries = _commentary_events(peer.received_events)
                assert len(commentaries) == 1
                assert "calendar_sync" in _extract_event_text(commentaries[0])

                finish_turn.set()
                await client.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Calendar synced." in f.get("text", ""),
                    timeout_s=5.0,
                )
                await client.hangup()
                await client.wait_for_control("session_ended")


async def test_approval_answered_mid_speech_and_llm_error_never_approves() -> None:
    """User can answer an Approval while the question is still speaking (barge-in without
    interrupting Hermes), and malformed/failing llm.oneshot output NEVER approves.
    """
    call_count = 0

    async def approval_prompt(
        server: FakeHermesServer,
        ws: web.WebSocketResponse,
        state: FakeSessionState,
        prompt_record: dict[str, Any],
    ) -> None:
        sid = state.session_id
        decision = await server.send_server_request(
            ws,
            "approval",
            {
                "session_id": sid,
                "prompt": "Restart the staging service?",
                "choices": ["once", "session", "always", "deny"],
            },
            timeout_s=10.0,
        )
        assert decision["approved"] is True
        assert decision["reason"] == "session"
        await server.send_ws_notification(
            ws, "message.complete", {"session_id": sid, "text": "Staging service restarted."}
        )

    def flaky_oneshot(params: dict[str, Any]) -> dict[str, Any]:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # First attempt returns unparseable non-JSON -> MUST NOT approve.
            return {"text": "I think maybe yes, not sure"}
        return {"text": json.dumps({"decision": "session"})}

    async with FakeHermesServer(token="mid-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.prompt_behavior = approval_prompt
        hermes_srv.oneshot_behavior = flaky_oneshot
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="mid-tok",
            silence_timeout_s=5.0,
        )
        policy = VoiceResiliencePolicy(config=cfg)
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            resilience_policy=policy,
            delegation_settle_s=0.04,
            aside_settle_s=0.04,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "office") as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None

                peer.emit_transcript_and_delegation(
                    ["Restart staging"], delegation_id="del_restart"
                )
                await client.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Restart the staging service?" in f.get("text", ""),
                    timeout_s=5.0,
                )
                # Do NOT send playback_done: user interrupts the approval prompt mid-sentence!
                assert client.current_state == "speaking"
                idx_before = len(client.all_control_frames)
                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "in_first", "text": "Uh sure maybe"},
                        "start_ms": 0,
                        "end_ms": 200,
                    }
                )
                # Playback flushed, Hermes NOT interrupted, unparseable oneshot asks to clarify.
                await client.wait_for_control("playback_flush", start_index=idx_before)
                await client.wait_for_control(
                    "transcript",
                    start_index=idx_before,
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "clear decision" in f.get("text", "").lower(),
                    timeout_s=5.0,
                )
                assert hermes_srv.approval_responses == []
                assert hermes_srv.control_calls == []

                # Clear follow-up after playback_done resolves approval cleanly.
                idx2 = len(client.all_control_frames)
                await client.playback_done()
                await client.wait_for_state("listening", start_index=idx2)
                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "in_second", "text": "Allow it for this session"},
                        "start_ms": 300,
                        "end_ms": 600,
                    }
                )
                await client.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Staging service restarted." in f.get("text", ""),
                    timeout_s=5.0,
                )
                assert len(hermes_srv.approval_responses) == 1
                assert hermes_srv.approval_responses[0]["approved"] is True
                assert hermes_srv.approval_responses[0]["reason"] == "session"
                assert hermes_srv.control_calls == []

                await client.hangup()
                await client.wait_for_control("session_ended")


async def test_farewell_cancelled_if_user_continues_speaking() -> None:
    """If the user starts speaking again before goodbye finishes, pending farewell hangup cancels."""
    async with FakeHermesServer(token="cf-tok", auto_trigger_delegation=False) as hermes_srv:
        hermes_srv.oneshot_behavior = lambda params: {
            "text": json.dumps(
                {"farewell": "done for now" in str(params.get("input") or params.get("prompt") or "").lower()}
            )
        }
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="cf-tok",
            silence_timeout_s=5.0,
        )
        policy = VoiceResiliencePolicy(
            config=cfg,
            farewell_settle_s=0.05,
            farewell_fallback_hangup_s=0.5,
        )
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            resilience_policy=policy,
            delegation_settle_s=0.04,
        ) as bridge:
            async with SimulatedRoomClient(bridge.base_url, "kitchen") as client:
                await client.wake()
                await client.wait_for_state("listening")
                peer = hermes_srv.last_peer
                assert peer is not None

                peer.send_wire_event(
                    {
                        "type": "input_transcript.added",
                        "item": {"id": "in_1", "text": "I'm done for now"},
                        "start_ms": 0,
                        "end_ms": 200,
                    }
                )
                peer.send_wire_event(
                    {
                        "type": "output_transcript.added",
                        "item": {"id": "out_1", "text": "Okay, see you later!"},
                        "start_ms": 250,
                        "end_ms": 500,
                    }
                )
                await client.wait_for_state("speaking")

                for _ in range(40):
                    if hermes_srv.oneshot_calls:
                        break
                    await asyncio.sleep(0.01)

                # User changes their mind and asks a new delegated question before playback_done!
                peer.emit_transcript_and_delegation(
                    ["Wait actually set a timer for five minutes"], delegation_id="del_timer"
                )
                await client.wait_for_control(
                    "transcript",
                    predicate=lambda f: f.get("speaker") == "assistant"
                    and "Hermes confirms:" in f.get("text", ""),
                    timeout_s=5.0,
                )
                assert client.session_ended_events == []
                assert bridge.coordinator.active_room_id == "kitchen"

                await client.hangup()
                await client.wait_for_control("session_ended")

