"""Protocol-seam tests for HermesClient REST and WebSocket JSON-RPC."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from aiohttp import web

from hermes_voice_bridge.config import BridgeConfig
from hermes_voice_bridge.errors import HermesRpcError
from hermes_voice_bridge.hermes.client import HermesClient
from tests.harness.fake_hermes import FakeHermesServer, FakeSessionState


async def test_rest_auth_profile_and_sdp_byte_exact() -> None:
    async with FakeHermesServer(token="secret-tok") as server:
        server.session_response_override = {
            "ok": True,
            "session": {"id": "v_1"},
            "transport": {"type": "webrtc", "sdp": "v=0\r\n"},
            "protocol": "frameless_bidi",
            "engine": "gpt-live",
        }
        cfg = BridgeConfig(
            hermes_base_url=server.base_url,
            hermes_session_token="secret-tok",
            hermes_profile="kitchen-profile",
        )
        async with HermesClient(cfg) as client:
            status = await client.get_voice_live_status()
            assert status.engines["gpt-live"].auth == "subscription"
            assert server.status_requests == [{"profile": "kitchen-profile"}]

            exact_sdp = "v=0\r\no=- 123 2 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\n"
            resp = await client.create_voice_live_session(exact_sdp, history=[{"role": "developer"}])
            assert resp.ok is True
            assert resp.protocol == "frameless_bidi"
            assert server.session_requests[0].sdp == exact_sdp
            assert server.session_requests[0].sdp.endswith("\r\n")
            assert server.session_requests[0].profile == "kitchen-profile"
            assert server.session_requests[0].history == [{"role": "developer"}]


async def test_rest_and_ws_reject_wrong_token() -> None:
    async with FakeHermesServer(token="right-token") as server:
        cfg = BridgeConfig(hermes_base_url=server.base_url, hermes_session_token="wrong-token")
        client = HermesClient(cfg)
        try:
            with pytest.raises(HermesRpcError) as exc_info:
                await client.get_voice_live_status()
            assert exc_info.value.code == 401

            with pytest.raises(HermesRpcError):
                await client.connect()
        finally:
            await client.close()


async def test_ws_canonical_sessions_controls_oneshot_and_events() -> None:
    async with FakeHermesServer(token="tok") as server:
        cfg = BridgeConfig(
            hermes_base_url=server.base_url,
            hermes_session_token="tok",
            hermes_profile="default-prof",
            voice_context_max_chars=50,
        )
        async with HermesClient(cfg) as client:
            assert client.is_ws_connected
            assert server.ws_capabilities == [{"server_requests": True}]

            created = await client.session_create(metadata={"room": "office"})
            sid = created["session_id"]
            stored_id = created["stored_session_id"]

            async with client.subscribe_events(session_id=sid) as events:
                submit_res = await client.prompt_submit(
                    sid,
                    "What is on my schedule?",
                    surface="voice-live",
                    voice_context="x" * 200,
                    interrupted=True,
                )
                assert submit_res["accepted"] is True
                gen = submit_res["execution_generation"]

                seen_methods: list[str] = []
                complete_text = ""
                while "message.complete" not in seen_methods:
                    ev = await asyncio.wait_for(events.get(), timeout=5.0)
                    seen_methods.append(ev.method)
                    if ev.method == "message.complete":
                        complete_text = ev.params["text"]

            assert "status.update" in seen_methods
            assert "message.start" in seen_methods
            assert "message.delta" in seen_methods
            assert "message.complete" in seen_methods
            assert "What is on my schedule?" in complete_text

            # Verify prompt.submit params and voice_context truncation.
            prompt_rec = server.submitted_prompts[0]
            assert prompt_rec["surface"] == "voice-live"
            assert prompt_rec["interrupted"] is True
            assert len(prompt_rec["voice_context"]) == 50

            # Mid-turn controls with execution_generation fencing.
            await client.session_interrupt(sid, execution_generation=gen)
            await client.session_steer(sid, "Keep it short", execution_generation=gen)
            await client.session_redirect(sid, "Check tomorrow instead", execution_generation=gen)
            assert [name for name, _ in server.control_calls] == [
                "session.interrupt",
                "session.steer",
                "session.redirect",
            ]
            assert all(p["execution_generation"] == gen for _, p in server.control_calls)

            # Detach and resume durable session.
            detach_res = await client.session_detach(sid)
            assert detach_res["detached"] is True
            resumed = await client.session_resume(stored_id)
            assert resumed["resumed"] is True
            assert resumed["session_id"] == sid

            # Stateless llm.oneshot.
            oneshot = await client.llm_oneshot(
                "Classify intent: continue kitchen conversation",
                system="Return JSON",
            )
            assert "continue kitchen conversation" in oneshot["text"]
            assert len(server.oneshot_calls) == 1


async def test_ws_tool_events_and_approval_clarify_server_requests() -> None:
    async def _interactive_turn(
        srv: FakeHermesServer,
        ws: web.WebSocketResponse,
        state: FakeSessionState,
        record: dict[str, Any],
    ) -> None:
        sid = state.session_id
        await srv.send_ws_notification(
            ws, "tool.start", {"session_id": sid, "tool": "smart_lock", "call_id": "c1"}
        )
        await srv.send_ws_notification(
            ws,
            "tool.progress",
            {"session_id": sid, "tool": "smart_lock", "call_id": "c1", "status": "waiting"},
        )
        approval_res = await srv.send_server_request(
            ws,
            "approval",
            {"session_id": sid, "request_id": "apr_1", "action": "unlock_front_door"},
        )
        clarify_res = await srv.send_server_request(
            ws,
            "clarify",
            {"session_id": sid, "request_id": "clr_1", "question": "Which timer duration?"},
        )
        await srv.send_ws_notification(
            ws, "tool.complete", {"session_id": sid, "tool": "smart_lock", "call_id": "c1"}
        )
        reply = f"approved={approval_res.get('approved')} clarify={clarify_res.get('response')}"
        await srv.send_ws_notification(ws, "message.complete", {"session_id": sid, "text": reply})

    async with FakeHermesServer(token="tok") as server:
        server.prompt_behavior = _interactive_turn
        cfg = BridgeConfig(hermes_base_url=server.base_url, hermes_session_token="tok")

        async with HermesClient(cfg) as client:
            sid = (await client.session_create())["session_id"]

            async def _on_approval(req: Any) -> None:
                await client.approval_respond(
                    req.request_id,
                    True,
                    session_id=req.session_id,
                    reason="user confirmed verbally",
                )

            async def _on_clarify(req: Any) -> None:
                await client.clarify_respond(
                    req.request_id,
                    "10 minutes",
                    session_id=req.session_id,
                )

            client.on_server_request("approval", _on_approval)
            client.on_server_request("clarify", _on_clarify)

            async with client.subscribe_events(session_id=sid) as events:
                await client.prompt_submit(sid, "Unlock door and set timer", surface="voice-live")
                methods: list[str] = []
                final_text = ""
                while "message.complete" not in methods:
                    ev = await asyncio.wait_for(events.get(), timeout=5.0)
                    methods.append(ev.method)
                    if ev.method == "message.complete":
                        final_text = ev.params["text"]

            assert methods == ["tool.start", "tool.progress", "tool.complete", "message.complete"]
            assert final_text == "approved=True clarify=10 minutes"
            assert server.approval_responses[0]["request_id"] == "apr_1"
            assert server.approval_responses[0]["approved"] is True
            assert server.clarify_responses[0]["request_id"] == "clr_1"
            assert server.clarify_responses[0]["response"] == "10 minutes"


async def test_ws_hermes_1_0_8_wrapped_event_envelope_and_canonical_params() -> None:
    """Verify real Hermes 1.0.8 method='event' wrapping and strict RPC schemas."""
    async with FakeHermesServer(token="tok") as server:
        # Override send_ws_notification to emit Hermes 1.0.8 wrapped event envelopes.
        async def _wrapped_notify(
            ws: web.WebSocketResponse, method: str, params: dict[str, Any]
        ) -> None:
            if ws.closed:
                return
            payload = dict(params)
            sid = payload.pop("session_id", "")
            await ws.send_json(
                {
                    "jsonrpc": "2.0",
                    "method": "event",
                    "params": {"type": method, "session_id": sid, "payload": payload},
                }
            )

        server.send_ws_notification = _wrapped_notify  # type: ignore[method-assign]

        async def _wrapped_turn(
            srv: FakeHermesServer,
            ws: web.WebSocketResponse,
            state: FakeSessionState,
            record: dict[str, Any],
        ) -> None:
            sid = state.session_id
            assert isinstance(record.get("submission_id"), str) and record["submission_id"]
            assert "metadata" not in record
            await _wrapped_notify(
                ws,
                "approval.request",
                {
                    "session_id": sid,
                    "prompt_id": "prm_1",
                    "execution_generation": 7,
                    "command": "echo hi",
                    "choices": ["once", "deny"],
                },
            )
            await _wrapped_notify(
                ws,
                "clarify.request",
                {
                    "session_id": sid,
                    "prompt_id": "clr_2",
                    "execution_generation": 7,
                    "question": "Which room?",
                },
            )
            await _wrapped_notify(ws, "message.delta", {"session_id": sid, "text": "Lis"})
            await _wrapped_notify(
                ws, "message.complete", {"session_id": sid, "text": "Lisbon"}
            )

        server.prompt_behavior = _wrapped_turn
        cfg = BridgeConfig(
            hermes_base_url=server.base_url,
            hermes_session_token="tok",
            hermes_profile="default",
        )

        async with HermesClient(cfg) as client:
            created = await client.session_create(metadata={"room_id": "kitchen"})
            sid = created["session_id"]

            # session.create must not send unknown 'metadata' key
            create_calls = [p for m, p in server.ws_rpc_calls if m == "session.create"]
            assert create_calls == [{"profile": "default"}]

            async def _on_approval(req: Any) -> None:
                await client.approval_respond(
                    req.request_id,
                    True,
                    session_id=req.session_id,
                    execution_generation=req.params["execution_generation"],
                    choice="once",
                )

            async def _on_clarify(req: Any) -> None:
                await client.clarify_respond(
                    req.request_id,
                    "kitchen",
                    session_id=req.session_id,
                    execution_generation=req.params["execution_generation"],
                )

            client.on_server_request("approval", _on_approval)
            client.on_server_request("clarify", _on_clarify)

            async with client.subscribe_events(session_id=sid) as events:
                await client.prompt_submit(
                    sid,
                    "Capital of Portugal?",
                    surface="voice-live",
                    voice_context="Active Room: kitchen",
                    metadata={"room_id": "kitchen"},
                )
                seen: list[str] = []
                while "message.complete" not in seen:
                    ev = await asyncio.wait_for(events.get(), timeout=5.0)
                    seen.append(ev.method)

            assert seen == ["message.delta", "message.complete"]
            await asyncio.sleep(0.05)
            assert server.approval_responses[-1] == {
                "session_id": sid,
                "execution_generation": 7,
                "prompt_id": "prm_1",
                "choice": "once",
            }
            assert server.clarify_responses[-1] == {
                "session_id": sid,
                "execution_generation": 7,
                "prompt_id": "clr_2",
                "answer": "kitchen",
            }

            # llm.oneshot uses instructions/input/profile (no prompt/system/response_format)
            await client.llm_oneshot(
                "check intent", system="return json", response_format={"type": "json_object"}
            )
            assert server.oneshot_calls[-1] == {
                "instructions": "return json",
                "input": "check intent",
                "profile": "default",
            }

            # session.detach sends subscription_id
            await client.session_detach(sid)
            detach_calls = [p for m, p in server.ws_rpc_calls if m == "session.detach"]
            assert detach_calls[-1]["session_id"] == sid
            assert detach_calls[-1]["subscription_id"] == created["subscription_id"]


async def test_update_gpt_live_voice_and_validation() -> None:
    secret_tok = "hermes-secret-voice-tok"
    async with FakeHermesServer(token=secret_tok) as server:
        cfg = BridgeConfig(
            hermes_base_url=server.base_url,
            hermes_session_token=secret_tok,
            hermes_profile="butler-profile",
        )
        async with HermesClient(cfg) as client:
            res = await client.update_gpt_live_voice("Arbor")
            assert res == {"ok": True}
            assert len(server.config_updates) == 1
            assert server.config_updates[0] == {
                "profile": "butler-profile",
                "body": {
                    "profile": "butler-profile",
                    "config": {"voice": {"gpt_live": {"voice": "arbor"}}},
                },
            }
            status = await client.get_voice_live_status()
            assert status.engines["gpt-live"].voice == "arbor"

            # Blank resets to Hermes profile default.
            await client.update_gpt_live_voice("")
            assert server.config_updates[-1]["body"]["config"]["voice"]["gpt_live"]["voice"] == ""

            # OpenAI Live API voices (like cedar) and custom voice IDs are accepted.
            await client.update_gpt_live_voice("Cedar")
            assert server.config_updates[-1]["body"]["config"]["voice"]["gpt_live"]["voice"] == "cedar"
            await client.update_gpt_live_voice("voice_CustomID42")
            assert (
                server.config_updates[-1]["body"]["config"]["voice"]["gpt_live"]["voice"]
                == "voice_CustomID42"
            )

            # Invalid whitespace/control-char voice names are rejected locally.
            with pytest.raises(ValueError, match="Invalid GPT-Live voice"):
                await client.update_gpt_live_voice("bad voice\n")
            assert len(server.config_updates) == 4

            # Upstream error sanitizes token and preserves status code.
            server.config_update_error = (409, f"config locked for {secret_tok}")
            with pytest.raises(HermesRpcError) as exc_info:
                await client.update_gpt_live_voice("vale")
            assert exc_info.value.code == 409
            assert secret_tok not in str(exc_info.value)

