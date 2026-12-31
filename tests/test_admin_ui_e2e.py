"""End-to-end Milestone 3 acceptance tests for the protected local admin UI and API."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from hermes_voice_bridge.admin.diagnostics import AdminDiagnosticsService
from hermes_voice_bridge.admin.registry import DeviceRegistry
from hermes_voice_bridge.app import BridgeServer
from hermes_voice_bridge.config import BridgeConfig
from hermes_voice_bridge.coordinator.resilience import VoiceResiliencePolicy
from hermes_voice_bridge.coordinator.rooms import RoomCoordinator
from hermes_voice_bridge.errors import HermesRpcError, SubscriptionAuthError
from hermes_voice_bridge.hermes.models import VoiceLiveEngineStatus, VoiceLiveStatus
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
from tests.harness.fake_hermes import FakeHermesServer
from tests.harness.room_client import SimulatedRoomClient

REPO_ROOT = Path(__file__).resolve().parent.parent


class _ManualClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, delta_s: float) -> float:
        self.now += delta_s
        return self.now


class _StubVoiceConnection(LiveVoiceConnection):
    def __init__(self, session_id: str = "admin_voice_1") -> None:
        self._session_id = session_id
        self._connected = True
        self.received_audio_chunks: list[bytes] = []
        self.speakable_texts: list[tuple[str, str | None]] = []
        self.commentary_texts: list[tuple[str, str | None]] = []
        self.event_queue: asyncio.Queue[VoiceWireEvent] = asyncio.Queue()
        self.output_audio_queue: asyncio.Queue[bytes] = asyncio.Queue()

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def protocol(self) -> str:
        return "frameless_bidi"

    @property
    def engine_name(self) -> str:
        return "gpt-live-stub"

    @property
    def is_connected(self) -> bool:
        return self._connected

    def push_input_audio(self, pcm_bytes: bytes, *, pad_tail: bool = False) -> int:
        if self._connected and pcm_bytes:
            self.received_audio_chunks.append(pcm_bytes)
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
        self.speakable_texts.append((text, delegation_id))
        self.event_queue.put_nowait(
            OutputTranscriptEvent(text=text, start_ms=0, end_ms=100, item_id="out_admin", raw={})
        )
        self.output_audio_queue.put_nowait(generate_pcm16_tone(60, frequency_hz=500.0))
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


class _ControllableVoiceEngine(VoiceEngine):
    name = "gpt-live-stub"

    def __init__(self, *, gated: bool = False) -> None:
        self._gated = gated
        self.connect_started = asyncio.Event()
        self.allow_connect = asyncio.Event()
        if not gated:
            self.allow_connect.set()
        self.connections: list[_StubVoiceConnection] = []
        self.preflight_error: Exception | None = None

    async def check_preflight(self) -> VoiceLiveStatus:
        if self.preflight_error is not None:
            raise self.preflight_error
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
        self.connect_started.set()
        await self.allow_connect.wait()
        conn = _StubVoiceConnection(session_id=f"admin_voice_{len(self.connections) + 1}")
        conn.event_queue.put_nowait(SessionStartedEvent(session_id=conn.session_id, raw={}))
        self.connections.append(conn)
        return conn


async def _find_device(
    http: aiohttp.ClientSession,
    base_url: str,
    device_id: str,
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    async with http.get(f"{base_url}/api/admin/devices", headers=headers) as resp:
        assert resp.status == 200
        body = await resp.json()
    for dev in body["all_devices"]:
        if dev["device_id"] == device_id:
            return dev
    raise AssertionError(f"Device {device_id!r} not found in {body['all_devices']!r}")


async def _wait_for_device_match(
    http: aiohttp.ClientSession,
    base_url: str,
    device_id: str,
    predicate: Any,
    *,
    headers: dict[str, str] | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout_s
    last: dict[str, Any] = {}
    while True:
        last = await _find_device(http, base_url, device_id, headers=headers)
        if predicate(last):
            return last
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(f"Condition not met for {device_id!r}; last={last!r}")
        await asyncio.sleep(0.03)


# ---------------------------------------------------------------------------
# High Priority Acceptance Check #5: Protected access (fail-closed)
# ---------------------------------------------------------------------------


async def test_admin_fail_closed_when_token_unset_and_rejects_unauthorized() -> None:
    async with FakeHermesServer(token="hermes-secret") as hermes_srv:
        # 1. Fail closed when ADMIN_TOKEN is unset.
        cfg_disabled = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="hermes-secret",
            admin_token="",
        )
        async with BridgeServer(
            cfg_disabled, host="127.0.0.1", port=0, voice_engine=_ControllableVoiceEngine()
        ) as bridge:
            async with aiohttp.ClientSession() as http:
                for method, path, body in (
                    ("GET", "/api/admin/auth/me", None),
                    ("POST", "/api/admin/auth/login", {"token": "anything"}),
                    ("GET", "/api/admin/overview", None),
                    ("GET", "/api/admin/devices", None),
                    ("GET", "/api/admin/diagnostics", None),
                    ("GET", "/api/admin/settings/timeouts", None),
                    ("PATCH", "/api/admin/settings/timeouts", {"silence_timeout_s": 10}),
                ):
                    async with http.request(method, f"{bridge.base_url}{path}", json=body) as resp:
                        assert resp.status == 401

                ws_url = bridge.base_url.replace("http://", "ws://", 1) + "/ws/admin"
                with pytest.raises(aiohttp.WSServerHandshakeError) as exc_info:
                    await http.ws_connect(ws_url)
                assert exc_info.value.status == 401

        # 2. Configured ADMIN_TOKEN rejects unauthenticated / wrong token, allows cookie & Bearer.
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="hermes-secret",
            admin_token="super-admin-token-42",
        )
        async with BridgeServer(
            cfg, host="127.0.0.1", port=0, voice_engine=_ControllableVoiceEngine()
        ) as bridge:
            async with aiohttp.ClientSession(
                cookie_jar=aiohttp.CookieJar(unsafe=True)
            ) as http:
                async with http.get(f"{bridge.base_url}/api/admin/devices") as resp:
                    assert resp.status == 401
                async with http.get(
                    f"{bridge.base_url}/api/admin/devices",
                    headers={"Authorization": "Bearer wrong-token"},
                ) as resp:
                    assert resp.status == 401
                async with http.patch(
                    f"{bridge.base_url}/api/admin/settings/timeouts",
                    json={"silence_timeout_s": 5},
                ) as resp:
                    assert resp.status == 401
                assert bridge.coordinator.get_timeout_settings()["silence_timeout_s"] == 15.0

                # Login with wrong token fails.
                async with http.post(
                    f"{bridge.base_url}/api/admin/auth/login",
                    json={"token": "wrong-token"},
                ) as resp:
                    assert resp.status == 401

                # Login with valid token sets HttpOnly SameSite=Strict cookie.
                async with http.post(
                    f"{bridge.base_url}/api/admin/auth/login",
                    json={"token": "super-admin-token-42"},
                ) as resp:
                    assert resp.status == 200
                    set_cookie = resp.headers.get("Set-Cookie", "")
                    assert "HttpOnly" in set_cookie
                    assert "SameSite=Strict" in set_cookie

                # Cookie works for REST and WS /ws/admin.
                async with http.get(f"{bridge.base_url}/api/admin/overview") as resp:
                    assert resp.status == 200
                    overview = await resp.json()
                    assert overview["ok"] is True

                ws_url = bridge.base_url.replace("http://", "ws://", 1) + "/ws/admin"
                async with http.ws_connect(ws_url) as ws:
                    snap = json.loads(await ws.receive_str(timeout=5.0))
                    assert snap["type"] == "snapshot"

                # Logout revokes session cookie.
                async with http.post(f"{bridge.base_url}/api/admin/auth/logout") as resp:
                    assert resp.status == 200
                async with http.get(f"{bridge.base_url}/api/admin/overview") as resp:
                    assert resp.status == 401

                # Bearer header also works.
                async with http.get(
                    f"{bridge.base_url}/api/admin/devices",
                    headers={"Authorization": "Bearer super-admin-token-42"},
                ) as resp:
                    assert resp.status == 200


# ---------------------------------------------------------------------------
# High Priority Acceptance Check #1: Two speakers, room reassignment isolation
# ---------------------------------------------------------------------------


async def test_two_speakers_independent_room_assignment() -> None:
    async with FakeHermesServer(token="hermes-tok") as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="hermes-tok",
            admin_token="admin-tok",
        )
        engine = _ControllableVoiceEngine()
        async with BridgeServer(cfg, host="127.0.0.1", port=0, voice_engine=engine) as bridge:
            headers = {"Authorization": "Bearer admin-tok"}
            async with (
                SimulatedRoomClient(bridge.base_url, "kitchen", device_id="speaker-kitchen") as kitchen,
                SimulatedRoomClient(bridge.base_url, "study", device_id="speaker-study") as study,
                aiohttp.ClientSession() as http,
            ):
                k_dev = await _find_device(http, bridge.base_url, "speaker-kitchen", headers=headers)
                s_dev = await _find_device(http, bridge.base_url, "speaker-study", headers=headers)
                assert k_dev["room_id"] == "kitchen"
                assert s_dev["room_id"] == "study"

                # Change ONLY speaker-study to living-room.
                async with http.post(
                    f"{bridge.base_url}/api/admin/devices/speaker-study/room",
                    headers=headers,
                    json={"room_id": "living-room"},
                ) as resp:
                    assert resp.status == 200
                    data = await resp.json()
                    assert data["device"]["room_id"] == "living-room"

                cmd = await study.wait_for_control(
                    "admin_command",
                    predicate=lambda f: f.get("command") == "assign_room",
                    timeout_s=5.0,
                )
                assert cmd["device_id"] == "speaker-study"
                assert cmd["room_id"] == "living-room"

                await asyncio.sleep(0.05)
                assert kitchen.admin_commands == []

                k_after = await _find_device(http, bridge.base_url, "speaker-kitchen", headers=headers)
                s_after = await _find_device(http, bridge.base_url, "speaker-study", headers=headers)
                assert k_after["room_id"] == "kitchen"
                assert s_after["room_id"] == "living-room"

                # Subsequent wake from speaker-study opens a Live voice connection for living-room.
                await study.wake()
                await study.wait_for_state("listening", timeout_s=5.0)
                assert bridge.coordinator.active_room_id == "living-room"


# ---------------------------------------------------------------------------
# High Priority Acceptance Check #2: Independent speaker live states
# ---------------------------------------------------------------------------


async def test_independent_live_speaker_states() -> None:
    reply_gate = asyncio.Event()

    async def slow_behavior(
        srv: FakeHermesServer, ws: Any, session: Any, _params: dict[str, Any]
    ) -> None:
        await reply_gate.wait()
        await srv.send_ws_notification(
            ws, "message.delta", {"session_id": session.session_id, "delta": "All clear."}
        )
        await srv.send_ws_notification(
            ws, "message.complete", {"session_id": session.session_id, "text": "All clear."}
        )

    async with FakeHermesServer(token="hermes-tok") as hermes_srv:
        hermes_srv.prompt_behavior = slow_behavior
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="hermes-tok",
            admin_token="admin-tok",
        )
        engine = _ControllableVoiceEngine()
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            voice_engine=engine,
            delegation_settle_s=0.02,
            delegation_hold_max_s=0.05,
        ) as bridge:
            headers = {"Authorization": "Bearer admin-tok"}
            async with (
                SimulatedRoomClient(bridge.base_url, "kitchen", device_id="speaker-a") as spk_a,
                SimulatedRoomClient(bridge.base_url, "study", device_id="speaker-b") as spk_b,
                aiohttp.ClientSession() as http,
            ):
                # Both start idle.
                assert (await _find_device(http, bridge.base_url, "speaker-a", headers=headers))["state"] == "idle"
                assert (await _find_device(http, bridge.base_url, "speaker-b", headers=headers))["state"] == "idle"

                # Wake speaker-a -> listening.
                await spk_a.wake()
                await spk_a.wait_for_state("listening", timeout_s=5.0)
                a_listen = await _wait_for_device_match(
                    http, bridge.base_url, "speaker-a", lambda d: d["state"] == "listening", headers=headers
                )
                assert a_listen["state"] == "listening"
                assert (await _find_device(http, bridge.base_url, "speaker-b", headers=headers))["state"] == "idle"

                # Trigger Delegation -> thinking.
                conn = engine.connections[-1]
                conn.event_queue.put_nowait(
                    DelegationCreatedEvent(
                        delegation_id="dlg-1",
                        item_type="delegation",
                        target="codex",
                        raw={},
                    )
                )
                conn.event_queue.put_nowait(
                    InputTranscriptEvent(text="Check status", start_ms=0, end_ms=100, item_id="in-1", raw={})
                )
                await spk_a.wait_for_state("thinking", timeout_s=5.0)
                a_think = await _wait_for_device_match(
                    http, bridge.base_url, "speaker-a", lambda d: d["state"] == "thinking", headers=headers
                )
                assert a_think["state"] == "thinking"
                assert (await _find_device(http, bridge.base_url, "speaker-b", headers=headers))["state"] == "idle"

                # Release Hermes reply -> speaking.
                reply_gate.set()
                await spk_a.wait_for_state("speaking", timeout_s=5.0)
                a_speak = await _wait_for_device_match(
                    http, bridge.base_url, "speaker-a", lambda d: d["state"] == "speaking", headers=headers
                )
                assert a_speak["state"] == "speaking"
                assert (await _find_device(http, bridge.base_url, "speaker-b", headers=headers))["state"] == "idle"

                # Hang up -> idle, then disconnect speaker-a -> offline.
                hangup_idx = len(spk_a.all_control_frames)
                await spk_a.hangup()
                await spk_a.wait_for_state("idle", start_index=hangup_idx, timeout_s=5.0)
                assert (await _find_device(http, bridge.base_url, "speaker-a", headers=headers))["state"] == "idle"

                await spk_a.close()
                a_off = await _wait_for_device_match(
                    http, bridge.base_url, "speaker-a", lambda d: d["state"] == "offline", headers=headers
                )
                assert a_off["state"] == "offline"
                assert a_off["connected"] is False
                # speaker-b stayed idle and connected the entire time.
                b_final = await _find_device(http, bridge.base_url, "speaker-b", headers=headers)
                assert b_final["state"] == "idle"
                assert b_final["connected"] is True


# ---------------------------------------------------------------------------
# High Priority Acceptance Check #3: Separate cloud mic status & staleness
# ---------------------------------------------------------------------------


async def test_cloud_mic_transmission_reported_separately_and_staleness() -> None:
    clock = _ManualClock(1000.0)
    registry = DeviceRegistry(stale_after_s=10.0, clock=clock)
    engine = _ControllableVoiceEngine(gated=True)

    async with FakeHermesServer(token="hermes-tok") as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="hermes-tok",
            admin_token="admin-tok",
        )
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            voice_engine=engine,
            device_registry=registry,
        ) as bridge:
            headers = {"Authorization": "Bearer admin-tok"}
            async with (
                SimulatedRoomClient(bridge.base_url, "kitchen", device_id="speaker-kitchen") as spk,
                aiohttp.ClientSession() as http,
            ):
                # 1. While listening with local buffering -> still "Not sending mic audio to cloud".
                await spk.send_telemetry(state="listening", capture_mode="local_buffering")
                dev = await _wait_for_device_match(
                    http, bridge.base_url, "speaker-kitchen", lambda d: d["state"] == "listening", headers=headers
                )
                assert dev["cloud_mic_state"] == "not_sending"
                assert dev["cloud_mic_label"] == "Not sending mic audio to cloud"

                # 2. While listening and sending audio to local bridge only -> still "Not sending mic audio to cloud".
                await spk.send_telemetry(state="listening", capture_mode="local_bridge_only")
                await spk.send_audio(generate_pcm16_tone(40))
                await asyncio.sleep(0.05)
                dev = await _find_device(http, bridge.base_url, "speaker-kitchen", headers=headers)
                assert dev["state"] == "listening"
                assert dev["cloud_mic_state"] == "not_sending"
                assert dev["cloud_mic_label"] == "Not sending mic audio to cloud"

                # 3. Wake (connecting + pre-connect buffering on bridge before GPT-Live opens) -> STILL not sending to cloud.
                await spk.wake()
                await asyncio.wait_for(engine.connect_started.wait(), timeout=5.0)
                await spk.send_audio(generate_pcm16_tone(40))
                await asyncio.sleep(0.05)
                dev = await _find_device(http, bridge.base_url, "speaker-kitchen", headers=headers)
                assert dev["state"] == "listening"
                assert dev["cloud_mic_state"] == "not_sending"
                assert dev["cloud_mic_label"] == "Not sending mic audio to cloud"

                # 4. Allow GPT-Live WebRTC connection to open and flush buffered audio -> NOW sending to cloud!
                engine.allow_connect.set()
                await spk.wait_for_state("listening", timeout_s=5.0)
                dev = await _wait_for_device_match(
                    http,
                    bridge.base_url,
                    "speaker-kitchen",
                    lambda d: d["cloud_mic_state"] == "sending",
                    headers=headers,
                )
                assert dev["cloud_mic_label"] == "Sending mic audio to cloud"
                assert len(engine.connections[-1].received_audio_chunks) >= 1

                # 5. Hang up -> back to "Not sending mic audio to cloud".
                await spk.hangup()
                await spk.wait_for_state("idle", timeout_s=5.0)
                dev = await _wait_for_device_match(
                    http,
                    bridge.base_url,
                    "speaker-kitchen",
                    lambda d: d["cloud_mic_state"] == "not_sending",
                    headers=headers,
                )
                assert dev["cloud_mic_label"] == "Not sending mic audio to cloud"

                # 6. Simulate stale reports -> "Cloud mic status unknown" until fresh data arrives.
                clock.advance(11.0)
                dev = await _find_device(http, bridge.base_url, "speaker-kitchen", headers=headers)
                assert dev["cloud_mic_state"] == "unknown"
                assert dev["cloud_mic_label"] == "Cloud mic status unknown"
                assert dev["telemetry_stale"] is True

                # Admin commands must NOT falsely refresh microphone telemetry freshness.
                async with http.post(
                    f"{bridge.base_url}/api/admin/devices/speaker-kitchen/volume",
                    headers=headers,
                    json={"volume": 65},
                ) as resp:
                    assert resp.status == 200
                    assert (await resp.json())["delivered"] is True
                dev = await _find_device(http, bridge.base_url, "speaker-kitchen", headers=headers)
                assert dev["cloud_mic_state"] == "unknown"
                assert dev["cloud_mic_label"] == "Cloud mic status unknown"

                await spk.send_telemetry(state="idle", capture_mode="idle")
                dev = await _wait_for_device_match(
                    http,
                    bridge.base_url,
                    "speaker-kitchen",
                    lambda d: d["cloud_mic_state"] == "not_sending",
                    headers=headers,
                )
                assert dev["cloud_mic_label"] == "Not sending mic audio to cloud"

                # 7. Simulate missing report -> "Cloud mic status unknown" until fresh telemetry arrives.
                await spk.send_telemetry(missing_report=True)
                dev = await _wait_for_device_match(
                    http,
                    bridge.base_url,
                    "speaker-kitchen",
                    lambda d: d["cloud_mic_state"] == "unknown",
                    headers=headers,
                )
                assert dev["cloud_mic_label"] == "Cloud mic status unknown"

                await spk.send_control({"type": "heartbeat"})
                dev = await _wait_for_device_match(
                    http,
                    bridge.base_url,
                    "speaker-kitchen",
                    lambda d: d["cloud_mic_state"] == "not_sending",
                    headers=headers,
                )
                assert dev["cloud_mic_label"] == "Not sending mic audio to cloud"


# ---------------------------------------------------------------------------
# High Priority Acceptance Check #4: Independent Hermes vs GPT-Live diagnostics
# ---------------------------------------------------------------------------


async def test_independent_hermes_and_gpt_live_diagnostics_no_credentials() -> None:
    hermes_secret = "HERMES_TOP_SECRET_999"
    admin_secret = "ADMIN_TOP_SECRET_888"
    hermes_healthy = {"ok": True}

    async def probe_hermes() -> bool:
        if not hermes_healthy["ok"]:
            raise HermesRpcError(
                f"Gateway rejected Bearer {hermes_secret} while admin={admin_secret}"
            )
        return True

    engine = _ControllableVoiceEngine()
    async with FakeHermesServer(token=hermes_secret) as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token=hermes_secret,
            admin_token=admin_secret,
        )
        from hermes_voice_bridge.hermes.client import HermesClient

        hermes_client = HermesClient(cfg)
        diag_svc = AdminDiagnosticsService(cfg, hermes_client, engine, hermes_probe=probe_hermes)
        try:
            async with BridgeServer(
                cfg,
                host="127.0.0.1",
                port=0,
                hermes_client=hermes_client,
                voice_engine=engine,
                admin_diagnostics=diag_svc,
            ) as bridge:
                headers = {"Authorization": f"Bearer {admin_secret}"}
                async with aiohttp.ClientSession() as http:
                    # 1. Both healthy.
                    async with http.get(f"{bridge.base_url}/api/admin/diagnostics", headers=headers) as resp:
                        assert resp.status == 200
                        raw_text = await resp.text()
                        assert hermes_secret not in raw_text
                        assert admin_secret not in raw_text
                        data = json.loads(raw_text)
                        assert data["ok"] is True
                        assert data["services"]["hermes"]["ok"] is True
                        assert data["services"]["gpt_live"]["ok"] is True

                    # 2. Fail ONLY GPT-Live with a message containing secrets.
                    engine.preflight_error = SubscriptionAuthError(
                        f"Subscription check failed for token={hermes_secret} and {admin_secret}"
                    )
                    async with http.get(f"{bridge.base_url}/api/admin/diagnostics", headers=headers) as resp:
                        assert resp.status == 200
                        raw_text = await resp.text()
                        assert hermes_secret not in raw_text
                        assert admin_secret not in raw_text
                        data = json.loads(raw_text)
                        assert data["ok"] is False
                        assert data["services"]["hermes"]["ok"] is True
                        assert data["services"]["gpt_live"]["ok"] is False

                    # 3. Restore GPT-Live, fail ONLY Hermes Gateway.
                    engine.preflight_error = None
                    hermes_healthy["ok"] = False
                    async with http.get(f"{bridge.base_url}/api/admin/diagnostics", headers=headers) as resp:
                        assert resp.status == 200
                        raw_text = await resp.text()
                        assert hermes_secret not in raw_text
                        assert admin_secret not in raw_text
                        data = json.loads(raw_text)
                        assert data["ok"] is False
                        assert data["services"]["hermes"]["ok"] is False
                        assert data["services"]["gpt_live"]["ok"] is True

                    # 4. Restore Hermes Gateway -> both recover.
                    hermes_healthy["ok"] = True
                    async with http.get(f"{bridge.base_url}/api/admin/diagnostics", headers=headers) as resp:
                        assert resp.status == 200
                        data = await resp.json()
                        assert data["ok"] is True
                        assert data["services"]["hermes"]["ok"] is True
                        assert data["services"]["gpt_live"]["ok"] is True
        finally:
            await hermes_client.close()


# ---------------------------------------------------------------------------
# Medium Priority Acceptance Check #6: Discover, pair, and targeted device commands
# ---------------------------------------------------------------------------


async def test_discover_pair_and_targeted_device_controls() -> None:
    async with FakeHermesServer(token="hermes-tok") as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="hermes-tok",
            admin_token="admin-tok",
        )
        engine = _ControllableVoiceEngine()
        async with BridgeServer(cfg, host="127.0.0.1", port=0, voice_engine=engine) as bridge:
            headers = {"Authorization": "Bearer admin-tok"}
            patio = SimulatedRoomClient(bridge.base_url, "patio", device_id="speaker-patio")
            async with (
                SimulatedRoomClient(bridge.base_url, "kitchen", device_id="speaker-kitchen") as kitchen,
                aiohttp.ClientSession() as http,
            ):
                await patio.connect_as_device(display_name="Patio Speaker", paired=False)
                try:
                    # Discovered speaker appears in discovered_devices, not paired devices.
                    async with http.get(f"{bridge.base_url}/api/admin/devices", headers=headers) as resp:
                        assert resp.status == 200
                        body = await resp.json()
                    assert any(d["device_id"] == "speaker-patio" for d in body["discovered_devices"])
                    assert not any(d["device_id"] == "speaker-patio" for d in body["devices"])

                    # Pair speaker-patio into patio.
                    async with http.post(
                        f"{bridge.base_url}/api/admin/devices/speaker-patio/pair",
                        headers=headers,
                        json={"room_id": "patio"},
                    ) as resp:
                        assert resp.status == 200
                        paired = (await resp.json())["device"]
                        assert paired["paired"] is True
                        assert paired["room_id"] == "patio"

                    pair_cmd = await patio.wait_for_control(
                        "admin_command",
                        predicate=lambda f: f.get("command") == "pair",
                        timeout_s=5.0,
                    )
                    assert pair_cmd["device_id"] == "speaker-patio"

                    # Change volume on ONLY speaker-patio.
                    async with http.post(
                        f"{bridge.base_url}/api/admin/devices/speaker-patio/volume",
                        headers=headers,
                        json={"volume": 85},
                    ) as resp:
                        assert resp.status == 200
                        assert (await resp.json())["device"]["volume"] == 85

                    vol_cmd = await patio.wait_for_control(
                        "admin_command",
                        predicate=lambda f: f.get("command") == "set_volume",
                        timeout_s=5.0,
                    )
                    assert vol_cmd["volume"] == 85

                    # Play test audio on ONLY speaker-patio.
                    async with http.post(
                        f"{bridge.base_url}/api/admin/devices/speaker-patio/test-audio",
                        headers=headers,
                        json={},
                    ) as resp:
                        assert resp.status == 200

                    test_cmd = await patio.wait_for_control(
                        "admin_command",
                        predicate=lambda f: f.get("command") == "play_test_audio",
                        timeout_s=5.0,
                    )
                    assert test_cmd["device_id"] == "speaker-patio"

                    # Adjust wake-word sensitivity on ONLY speaker-patio.
                    async with http.post(
                        f"{bridge.base_url}/api/admin/devices/speaker-patio/wake-sensitivity",
                        headers=headers,
                        json={"wake_sensitivity": 0.75},
                    ) as resp:
                        assert resp.status == 200
                        assert (await resp.json())["device"]["wake_sensitivity"] == 0.75

                    wake_cmd = await patio.wait_for_control(
                        "admin_command",
                        predicate=lambda f: f.get("command") == "set_wake_sensitivity",
                        timeout_s=5.0,
                    )
                    assert wake_cmd["wake_sensitivity"] == 0.75

                    # Kitchen speaker received ZERO commands and kept default settings.
                    await asyncio.sleep(0.05)
                    assert kitchen.admin_commands == []
                    k_dev = await _find_device(http, bridge.base_url, "speaker-kitchen", headers=headers)
                    assert k_dev["volume"] == 70
                    assert k_dev["wake_sensitivity"] == 0.5

                    # Also verify REST discovery registration for simulated onboarding.
                    async with http.post(
                        f"{bridge.base_url}/api/admin/devices/discover",
                        headers=headers,
                        json={"device_id": "speaker-hallway", "display_name": "Hallway Speaker"},
                    ) as resp:
                        assert resp.status == 201
                        disc = (await resp.json())["device"]
                        assert disc["paired"] is False
                        assert disc["device_id"] == "speaker-hallway"

                    # Offline speaker cannot play test audio (409) and reports delivered=False on saved volume.
                    async with http.post(
                        f"{bridge.base_url}/api/admin/devices/speaker-hallway/test-audio",
                        headers=headers,
                        json={},
                    ) as resp:
                        assert resp.status == 409
                        assert (await resp.json())["error"] == "device_offline"

                    async with http.post(
                        f"{bridge.base_url}/api/admin/devices/speaker-hallway/volume",
                        headers=headers,
                        json={"volume": 40},
                    ) as resp:
                        assert resp.status == 200
                        vol_body = await resp.json()
                        assert vol_body["delivered"] is False
                        assert vol_body["device"]["volume"] == 40
                finally:
                    await patio.close()


# ---------------------------------------------------------------------------
# Medium Priority Acceptance Check #7: Independent silence & inactivity timeouts
# ---------------------------------------------------------------------------


async def test_independent_timeouts_silence_vs_room_inactivity() -> None:
    room_clock = _ManualClock(5000.0)
    room_coordinator = RoomCoordinator(inactivity_timeout_s=1800.0, clock=room_clock)
    resilience = VoiceResiliencePolicy(silence_timeout_s=30.0)
    engine = _ControllableVoiceEngine()

    async with FakeHermesServer(token="hermes-tok") as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="hermes-tok",
            admin_token="admin-tok",
            silence_timeout_s=30.0,
            room_inactivity_timeout_s=1800.0,
        )
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            voice_engine=engine,
            room_provider=room_coordinator,
            resilience_policy=resilience,
        ) as bridge:
            headers = {"Authorization": "Bearer admin-tok"}
            async with (
                SimulatedRoomClient(bridge.base_url, "kitchen", device_id="speaker-kitchen") as spk,
                aiohttp.ClientSession() as http,
            ):
                # 1. Change ONLY silence_timeout_s to 0.15 s; inactivity window stays 1800 s.
                async with http.patch(
                    f"{bridge.base_url}/api/admin/settings/timeouts",
                    headers=headers,
                    json={"silence_timeout_s": 0.15},
                ) as resp:
                    assert resp.status == 200
                    timeouts = (await resp.json())["timeouts"]
                    assert timeouts["silence_timeout_s"] == 0.15
                    assert timeouts["room_inactivity_timeout_s"] == 1800.0

                # Wake, finish playback -> silence timer closes Live voice connection automatically.
                await spk.wake()
                await spk.wait_for_state("listening", timeout_s=5.0)
                first_sid = room_coordinator.get_room_state("kitchen")
                assert first_sid is not None and first_sid.active_session_id is not None

                ended_idx = len(spk.all_control_frames)
                await spk.playback_done()
                ended = await spk.wait_for_control(
                    "session_ended",
                    start_index=ended_idx,
                    predicate=lambda f: f.get("reason") == "silence_timeout",
                    timeout_s=5.0,
                )
                assert ended["reason"] == "silence_timeout"

                # Next wake within inactivity window resumes the SAME Room conversation!
                listen_idx = len(spk.all_control_frames)
                await spk.wake()
                await spk.wait_for_state("listening", start_index=listen_idx, timeout_s=5.0)
                resumed_state = room_coordinator.get_room_state("kitchen")
                assert resumed_state is not None
                assert resumed_state.active_session_id == first_sid.active_session_id

                await spk.hangup()
                await spk.wait_for_state("idle", start_index=listen_idx, timeout_s=5.0)

                # 2. Change ONLY room_inactivity_timeout_s to 60 s; silence_timeout_s stays 0.15 s.
                async with http.patch(
                    f"{bridge.base_url}/api/admin/settings/timeouts",
                    headers=headers,
                    json={"room_inactivity_timeout_s": 60.0},
                ) as resp:
                    assert resp.status == 200
                    timeouts = (await resp.json())["timeouts"]
                    assert timeouts["silence_timeout_s"] == 0.15
                    assert timeouts["room_inactivity_timeout_s"] == 60.0

                # Advance room clock past 60 s -> next normal wake starts a FRESH Hermes session!
                room_clock.advance(61.0)
                fresh_idx = len(spk.all_control_frames)
                await spk.wake()
                await spk.wait_for_state("listening", start_index=fresh_idx, timeout_s=5.0)
                fresh_state = room_coordinator.get_room_state("kitchen")
                assert fresh_state is not None
                assert fresh_state.active_session_id is not None
                assert fresh_state.active_session_id != first_sid.active_session_id


# ---------------------------------------------------------------------------
# Design System & Scope Exclusion Verification (DESIGN.md + docs/admin-ui.md)
# ---------------------------------------------------------------------------


async def test_admin_ui_assets_aurora_gold_design_and_scope_exclusions() -> None:
    async with FakeHermesServer(token="hermes-secret") as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="hermes-secret",
            admin_token="admin-secret",
        )
        async with BridgeServer(
            cfg, host="127.0.0.1", port=0, voice_engine=_ControllableVoiceEngine()
        ) as bridge:
            async with aiohttp.ClientSession(
                cookie_jar=aiohttp.CookieJar(unsafe=True)
            ) as http:
                async with http.get(f"{bridge.base_url}/admin") as resp:
                    assert resp.status == 200
                    html = await resp.text()
                async with http.get(f"{bridge.base_url}/admin/static/styles.css") as resp:
                    assert resp.status == 200
                    css = await resp.text()
                async with http.get(f"{bridge.base_url}/admin/static/app.js") as resp:
                    assert resp.status == 200
                    js = await resp.text()
                async with http.get(f"{bridge.base_url}/admin/static/icon.svg") as resp:
                    assert resp.status == 200
                    served_icon = (await resp.text()).strip()
                async with http.get(f"{bridge.base_url}/admin/static/favicon.svg") as resp:
                    assert resp.status == 200
                    served_favicon = (await resp.text()).strip()

                # Verbatim brand artwork from assets/icons/.
                assert served_icon == (REPO_ROOT / "assets/icons/icon.svg").read_text(encoding="utf-8").strip()
                assert served_favicon == (REPO_ROOT / "assets/icons/favicon.svg").read_text(encoding="utf-8").strip()

                # Aurora Gold Channel Rack x Split Workbench tokens & accessibility rules from DESIGN.md.
                for token in (
                    "#0C1C26",
                    "#485B69",
                    "#0F5A9C",
                    "#7CBBFA",
                    "#006B5E",
                    "#58E9CE",
                    "#874800",
                    "#FFCC66",
                    "#A92D3E",
                    "#FFA1A8",
                    "#D49A18",
                    "#080B0E",
                    "#101419",
                    "outline-offset: 3px",
                    "min-height: 44px",
                ):
                    assert token in css

                # Exact action verbs, safe POST login form without name="token", & cloud mic labels.
                for label in ("Save timeouts", "Check connections", "Play test audio", 'method="post"'):
                    assert label in html
                assert 'name="token"' not in html
                for label in ("View device", "Pair device", "Cloud mic status unknown"):
                    assert label in js

                # Strictly exclude recordings, transcripts, history, memory, approvals, credentials.
                lower_html = html.lower()
                for forbidden in (
                    "hermes-secret",
                    "admin-secret",
                    "transcript",
                    "conversation history",
                    "hindsight",
                    "long-term memory",
                    "approval queue",
                    "audio recordings",
                ):
                    assert forbidden not in lower_html

                # Authenticated overview JSON also excludes forbidden domains & credentials.
                async with http.get(
                    f"{bridge.base_url}/api/admin/overview",
                    headers={"Authorization": "Bearer admin-secret"},
                ) as resp:
                    assert resp.status == 200
                    raw = await resp.text()
                    assert "hermes-secret" not in raw
                    assert "admin-secret" not in raw
                    payload = json.loads(raw)
                    for forbidden_key in ("transcripts", "recordings", "history", "memory", "approvals"):
                        assert forbidden_key not in payload


# ---------------------------------------------------------------------------
# Code-Review Security & Concurrency Regressions
# ---------------------------------------------------------------------------


async def test_healthz_hides_room_status_and_admin_ws_closes_on_logout_and_origin_check() -> None:
    async with FakeHermesServer(token="hermes-tok") as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="hermes-tok",
            admin_token="admin-secret-99",
        )
        engine = _ControllableVoiceEngine()
        async with BridgeServer(cfg, host="127.0.0.1", port=0, voice_engine=engine) as bridge:
            async with (
                SimulatedRoomClient(bridge.base_url, "kitchen", device_id="speaker-kitchen"),
                aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as http,
            ):
                # 1. Unauthorized /healthz exposes only service health when ADMIN_TOKEN is configured.
                async with http.get(f"{bridge.base_url}/healthz") as resp:
                    assert resp.status == 200
                    body = await resp.json()
                    assert body == {"ok": True, "status": "ok"}

                # 2. Cookie login, foreign Origin rejected on mutation and WS.
                async with http.post(
                    f"{bridge.base_url}/api/admin/auth/login",
                    json={"token": "admin-secret-99"},
                ) as resp:
                    assert resp.status == 200

                async with http.patch(
                    f"{bridge.base_url}/api/admin/settings/timeouts",
                    headers={"Origin": "http://127.0.0.1:9999"},
                    json={"silence_timeout_s": 10},
                ) as resp:
                    assert resp.status == 403

                ws_url = bridge.base_url.replace("http://", "ws://", 1) + "/ws/admin"
                with pytest.raises(aiohttp.WSServerHandshakeError) as exc_info:
                    await http.ws_connect(ws_url, headers={"Origin": "http://127.0.0.1:9999"})
                assert exc_info.value.status == 403

                # 3. Open cookie-backed WS closes with 4401 when session is logged out.
                async with http.ws_connect(ws_url) as ws:
                    snap = json.loads(await ws.receive_str(timeout=5.0))
                    assert snap["type"] == "snapshot"

                    async with http.post(f"{bridge.base_url}/api/admin/auth/logout") as resp:
                        assert resp.status == 200

                    closed_msg = await ws.receive(timeout=5.0)
                    assert closed_msg.type in (
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSING,
                        aiohttp.WSMsgType.CLOSED,
                    )
                    assert ws.close_code == 4401


async def test_live_room_reassignment_persists_new_room_and_two_speakers_sink_isolation() -> None:
    async with FakeHermesServer(token="hermes-tok") as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="hermes-tok",
            admin_token="admin-tok",
        )
        engine = _ControllableVoiceEngine()
        async with BridgeServer(cfg, host="127.0.0.1", port=0, voice_engine=engine) as bridge:
            headers = {"Authorization": "Bearer admin-tok"}
            async with (
                SimulatedRoomClient(bridge.base_url, "kitchen", device_id="spk-a") as spk_a,
                SimulatedRoomClient(bridge.base_url, "study", device_id="spk-b") as spk_b,
                aiohttp.ClientSession() as http,
            ):
                # 1. Reassign spk-a WHILE it is actively listening in kitchen -> must stay in office!
                await spk_a.wake()
                await spk_a.wait_for_state("listening", timeout_s=5.0)

                async with http.post(
                    f"{bridge.base_url}/api/admin/devices/spk-a/room",
                    headers=headers,
                    json={"room_id": "office"},
                ) as resp:
                    assert resp.status == 200
                    assert (await resp.json())["device"]["room_id"] == "office"

                await asyncio.sleep(0.05)
                a_after = await _find_device(http, bridge.base_url, "spk-a", headers=headers)
                assert a_after["room_id"] == "office"
                assert a_after["state"] == "idle"

                # Next wake from spk-a opens office (not kitchen!).
                idx = len(spk_a.all_control_frames)
                await spk_a.wake()
                await spk_a.wait_for_state("listening", start_index=idx, timeout_s=5.0)
                assert bridge.coordinator.active_room_id == "office"
                await spk_a.hangup()
                await spk_a.wait_for_state("idle", start_index=idx, timeout_s=5.0)

                # 2. Move spk-b into office too, then wake spk-a -> call must bind to spk-a's sink!
                async with http.post(
                    f"{bridge.base_url}/api/admin/devices/spk-b/room",
                    headers=headers,
                    json={"room_id": "office"},
                ) as resp:
                    assert resp.status == 200

                a_idx = len(spk_a.all_control_frames)
                await spk_a.wake()
                await spk_a.wait_for_state("listening", start_index=a_idx, timeout_s=5.0)
                assert bridge.coordinator._active_call is not None
                assert bridge.coordinator._active_call.device_id == "spk-a"

                # Disconnecting spk-b must NOT remove office while spk-a is still connected.
                await spk_b.close()
                await asyncio.sleep(0.05)
                assert "office" in bridge.coordinator.connected_rooms


async def test_offline_settings_replayed_on_reconnect_and_heartbeat_cannot_fake_sending() -> None:
    clock = _ManualClock(2000.0)
    registry = DeviceRegistry(stale_after_s=5.0, clock=clock)
    engine = _ControllableVoiceEngine()

    async with FakeHermesServer(token="hermes-tok") as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="hermes-tok",
            admin_token="admin-tok",
        )
        async with BridgeServer(
            cfg,
            host="127.0.0.1",
            port=0,
            voice_engine=engine,
            device_registry=registry,
        ) as bridge:
            headers = {"Authorization": "Bearer admin-tok"}
            async with aiohttp.ClientSession() as http:
                # Connect spk-1, send audio to cloud, then let audio go stale while sending only a heartbeat.
                spk = SimulatedRoomClient(bridge.base_url, "kitchen", device_id="spk-1")
                await spk.connect()
                await spk.wake()
                await spk.wait_for_state("listening", timeout_s=5.0)
                await spk.send_audio(generate_pcm16_tone(40))
                await _wait_for_device_match(
                    http, bridge.base_url, "spk-1", lambda d: d["cloud_mic_state"] == "sending", headers=headers
                )

                # Advance past stale threshold without sending more audio, then send a heartbeat.
                clock.advance(6.0)
                await spk.send_control({"type": "heartbeat"})
                await asyncio.sleep(0.05)
                dev = await _find_device(http, bridge.base_url, "spk-1", headers=headers)
                # Heartbeat refreshes liveness but MUST NOT revive "sending" without fresh cloud audio!
                assert dev["cloud_mic_state"] == "not_sending"

                # Disconnect, change room & volume while offline, then reconnect with old room URL.
                await spk.close()
                await _wait_for_device_match(
                    http, bridge.base_url, "spk-1", lambda d: d["state"] == "offline", headers=headers
                )

                async with http.post(
                    f"{bridge.base_url}/api/admin/devices/spk-1/room",
                    headers=headers,
                    json={"room_id": "den"},
                ) as resp:
                    assert resp.status == 200
                    assert (await resp.json())["delivered"] is False
                async with http.post(
                    f"{bridge.base_url}/api/admin/devices/spk-1/volume",
                    headers=headers,
                    json={"volume": 42},
                ) as resp:
                    assert resp.status == 200
                    assert (await resp.json())["delivered"] is False

                spk2 = SimulatedRoomClient(bridge.base_url, "kitchen", device_id="spk-1")
                await spk2.connect()
                try:
                    room_cmd = await spk2.wait_for_control(
                        "admin_command",
                        predicate=lambda f: f.get("command") == "assign_room",
                        timeout_s=5.0,
                    )
                    vol_cmd = await spk2.wait_for_control(
                        "admin_command",
                        predicate=lambda f: f.get("command") == "set_volume",
                        timeout_s=5.0,
                    )
                    assert room_cmd["room_id"] == "den"
                    assert vol_cmd["volume"] == 42
                    dev_reconnected = await _find_device(http, bridge.base_url, "spk-1", headers=headers)
                    assert dev_reconnected["room_id"] == "den"
                finally:
                    await spk2.close()


async def test_concurrent_diagnostics_and_non_finite_timeout_rejection() -> None:
    async with FakeHermesServer(token="hermes-tok") as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="hermes-tok",
            admin_token="admin-tok",
        )
        engine = _ControllableVoiceEngine()
        async with BridgeServer(cfg, host="127.0.0.1", port=0, voice_engine=engine) as bridge:
            headers = {"Authorization": "Bearer admin-tok"}
            async with aiohttp.ClientSession() as http:
                # Two concurrent diagnostics requests on an initially disconnected HermesClient must both succeed.
                r1, r2 = await asyncio.gather(
                    http.get(f"{bridge.base_url}/api/admin/diagnostics", headers=headers),
                    http.get(f"{bridge.base_url}/api/admin/diagnostics", headers=headers),
                )
                async with r1, r2:
                    assert r1.status == 200
                    assert r2.status == 200
                    b1 = await r1.json()
                    b2 = await r2.json()
                    assert b1["ok"] is True
                    assert b2["ok"] is True

                # Non-finite / non-positive timeout values rejected cleanly.
                async with http.patch(
                    f"{bridge.base_url}/api/admin/settings/timeouts",
                    headers={**headers, "Content-Type": "application/json"},
                    data='{"silence_timeout_s": NaN}',
                ) as resp:
                    assert resp.status == 400
                async with http.patch(
                    f"{bridge.base_url}/api/admin/settings/timeouts",
                    headers={**headers, "Content-Type": "application/json"},
                    data='{"room_inactivity_timeout_s": Infinity}',
                ) as resp:
                    assert resp.status == 400


async def test_admin_gpt_live_voice_picker_end_to_end() -> None:
    hermes_secret = "hermes-super-secret-voice-987"
    async with FakeHermesServer(token=hermes_secret) as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token=hermes_secret,
            hermes_profile="home",
            admin_token="admin-tok",
        )
        async with BridgeServer(cfg, host="127.0.0.1", port=0) as bridge:
            headers = {"Authorization": "Bearer admin-tok"}
            async with aiohttp.ClientSession() as http:
                # Admin HTML exposes the GPT-Live voice form.
                async with http.get(f"{bridge.base_url}/admin") as resp:
                    assert resp.status == 200
                    page_html = await resp.text()
                    assert 'id="hermes-voice-form"' in page_html
                    assert 'id="hermes-voice-select"' in page_html
                    assert 'id="hermes-voice-save-btn"' in page_html

                # Unauthenticated voice endpoints are rejected.
                async with http.get(f"{bridge.base_url}/api/admin/settings/voice") as resp:
                    assert resp.status == 401
                async with http.post(
                    f"{bridge.base_url}/api/admin/settings/voice",
                    json={"voice": "arbor"},
                ) as resp:
                    assert resp.status == 401

                # Overview surfaces voice catalog and active voice from Hermes.
                async with http.get(
                    f"{bridge.base_url}/api/admin/overview", headers=headers
                ) as resp:
                    assert resp.status == 200
                    overview = await resp.json()
                    voice_ids = [v["id"] for v in overview["gpt_live_voices"]]
                    assert "" in voice_ids
                    assert "arbor" in voice_ids
                    assert "vale" in voice_ids
                    assert "cedar" not in voice_ids
                    assert overview["diagnostics"]["services"]["gpt_live"]["voice"] == "sol"

                # Connect an admin WebSocket to confirm live broadcast on voice change.
                async with http.ws_connect(
                    f"{bridge.base_url.replace('http://', 'ws://')}/ws/admin",
                    headers=headers,
                ) as admin_ws:
                    snapshot = await admin_ws.receive_json(timeout=5.0)
                    assert snapshot["type"] == "snapshot"

                    # Save "arbor" via admin API -> Hermes PUT /api/config -> diagnostics updated.
                    async with http.post(
                        f"{bridge.base_url}/api/admin/settings/voice",
                        headers=headers,
                        json={"voice": "arbor"},
                    ) as resp:
                        assert resp.status == 200
                        data = await resp.json()
                        assert data["ok"] is True
                        assert data["voice"] == "arbor"
                        assert data["diagnostics"]["services"]["gpt_live"]["voice"] == "arbor"
                        assert "arbor" in data["diagnostics"]["services"]["gpt_live"]["summary"]

                    ws_event = await admin_ws.receive_json(timeout=5.0)
                    assert ws_event == {"type": "gpt_live_voice_updated", "voice": "arbor"}

                assert hermes_srv.config_updates[-1] == {
                    "profile": "home",
                    "body": {
                        "profile": "home",
                        "config": {"voice": {"gpt_live": {"voice": "arbor"}}},
                    },
                }

                # GET /api/admin/settings/voice reflects the updated voice.
                async with http.get(
                    f"{bridge.base_url}/api/admin/settings/voice", headers=headers
                ) as resp:
                    assert resp.status == 200
                    body = await resp.json()
                    assert body["voice"] == "arbor"

                # Reset to default (empty string).
                async with http.post(
                    f"{bridge.base_url}/api/admin/settings/voice",
                    headers=headers,
                    json={"voice": ""},
                ) as resp:
                    assert resp.status == 200
                    body = await resp.json()
                    assert body["voice"] == ""
                    assert body["diagnostics"]["services"]["gpt_live"]["voice"] == ""

                # Accept API voices (e.g. cedar) and reject invalid whitespace/non-string payloads.
                async with http.post(
                    f"{bridge.base_url}/api/admin/settings/voice",
                    headers=headers,
                    json={"voice": "cedar"},
                ) as resp:
                    assert resp.status == 200
                    body = await resp.json()
                    assert body["voice"] == "cedar"
                async with http.post(
                    f"{bridge.base_url}/api/admin/settings/voice",
                    headers=headers,
                    json={"voice": "bad voice\n"},
                ) as resp:
                    assert resp.status == 400
                async with http.post(
                    f"{bridge.base_url}/api/admin/settings/voice",
                    headers=headers,
                    json={"voice": 123},
                ) as resp:
                    assert resp.status == 400

                # Locked Hermes config returns 409 without leaking secrets.
                hermes_srv.config_update_error = (409, f"managed config locked ({hermes_secret})")
                async with http.post(
                    f"{bridge.base_url}/api/admin/settings/voice",
                    headers=headers,
                    json={"voice": "vale"},
                ) as resp:
                    assert resp.status == 409
                    raw = await resp.text()
                    assert hermes_secret not in raw
                    body = json.loads(raw)
                    assert body["error"] == "hermes_config_locked"

                # Generic Hermes failure returns 502 without leaking secrets.
                hermes_srv.config_update_error = (500, f"internal error {hermes_secret}")
                async with http.post(
                    f"{bridge.base_url}/api/admin/settings/voice",
                    headers=headers,
                    json={"voice": "vale"},
                ) as resp:
                    assert resp.status == 502
                    raw = await resp.text()
                    assert hermes_secret not in raw
                    body = json.loads(raw)
                    assert body["error"] == "hermes_config_error"


async def test_admin_gpt_live_voice_preview_wav_caching_and_restore() -> None:
    import io
    import wave

    from hermes_voice_bridge.coordinator.session import VOICE_PREVIEW_TEXT
    from hermes_voice_bridge.errors import VoiceConnectionError

    hermes_secret = "hermes-preview-secret-777"
    async with FakeHermesServer(token=hermes_secret) as hermes_srv:
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token=hermes_secret,
            hermes_profile="home",
            admin_token="admin-tok",
        )
        engine = _ControllableVoiceEngine()

        # Make stub engine reflect FakeHermesServer's current voice and allow connect failures.
        connect_fail_flag = {"fail": False}
        orig_connect = engine.connect

        async def _preflight_from_hermes() -> VoiceLiveStatus:
            if engine.preflight_error is not None:
                raise engine.preflight_error
            cur_voice = hermes_srv.voice_live_status["engines"]["gpt-live"].get("voice", "")
            return VoiceLiveStatus(
                engines={
                    "gpt-live": VoiceLiveEngineStatus(
                        available=True,
                        auth="subscription",
                        source="ChatGPT subscription",
                        model="gpt-live-1.1-codex",
                        voice=cur_voice,
                    )
                }
            )

        async def _connect_with_toggle(
            context: VoiceSessionContext | None = None,
        ) -> LiveVoiceConnection:
            if connect_fail_flag["fail"]:
                raise VoiceConnectionError(f"boom {hermes_secret}")
            return await orig_connect(context)

        engine.check_preflight = _preflight_from_hermes  # type: ignore[method-assign]
        engine.connect = _connect_with_toggle  # type: ignore[method-assign]

        async with BridgeServer(cfg, host="127.0.0.1", port=0, voice_engine=engine) as bridge:
            headers = {"Authorization": "Bearer admin-tok"}
            async with aiohttp.ClientSession() as http:
                # Admin HTML includes preview button and audio element.
                async with http.get(f"{bridge.base_url}/admin") as resp:
                    assert resp.status == 200
                    page_html = await resp.text()
                    assert 'id="hermes-voice-preview-btn"' in page_html
                    assert 'id="hermes-voice-preview-audio"' in page_html

                # Unauthenticated preview rejected.
                async with http.post(
                    f"{bridge.base_url}/api/admin/settings/voice/preview",
                    json={"voice": "arbor"},
                ) as resp:
                    assert resp.status == 401

                # Previewing "arbor" while Hermes is set to "sol": swaps to arbor, connects,
                # restores sol, speaks VOICE_PREVIEW_TEXT, and returns valid 24kHz mono WAV.
                async with http.post(
                    f"{bridge.base_url}/api/admin/settings/voice/preview",
                    headers=headers,
                    json={"voice": "arbor"},
                ) as resp:
                    assert resp.status == 200
                    assert resp.headers["Content-Type"].startswith("audio/wav")
                    assert resp.headers["X-Voice-Preview-Cached"] == "0"
                    wav_bytes = await resp.read()

                with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
                    assert wf.getnchannels() == 1
                    assert wf.getsampwidth() == 2
                    assert wf.getframerate() == 24000
                    assert wf.getnframes() > 0

                assert len(engine.connections) == 1
                assert engine.connections[0].speakable_texts == [(VOICE_PREVIEW_TEXT, None)]
                assert engine.connections[0].is_connected is False
                # Swapped to arbor, then immediately restored to sol.
                voices_written = [
                    u["body"]["config"]["voice"]["gpt_live"]["voice"]
                    for u in hermes_srv.config_updates
                ]
                assert voices_written == ["arbor", "sol"]
                assert hermes_srv.voice_live_status["engines"]["gpt-live"]["voice"] == "sol"

                # Second preview of "arbor" is served from memory cache without reconnecting.
                async with http.post(
                    f"{bridge.base_url}/api/admin/settings/voice/preview",
                    headers=headers,
                    json={"voice": "arbor"},
                ) as resp:
                    assert resp.status == 200
                    assert resp.headers["X-Voice-Preview-Cached"] == "1"
                    assert await resp.read() == wav_bytes
                assert len(engine.connections) == 1
                assert len(hermes_srv.config_updates) == 2

                # Previewing currently active voice ("sol") does NOT mutate Hermes config.
                async with http.post(
                    f"{bridge.base_url}/api/admin/settings/voice/preview",
                    headers=headers,
                    json={"voice": "sol"},
                ) as resp:
                    assert resp.status == 200
                    assert resp.headers["X-Voice-Preview-Cached"] == "0"
                assert len(hermes_srv.config_updates) == 2

                # Invalid voice rejected with 400.
                async with http.post(
                    f"{bridge.base_url}/api/admin/settings/voice/preview",
                    headers=headers,
                    json={"voice": "bad voice\n"},
                ) as resp:
                    assert resp.status == 400

                # If connect() fails during preview of "vale", Hermes voice is still restored to "sol"
                # and secret is never leaked.
                connect_fail_flag["fail"] = True
                async with http.post(
                    f"{bridge.base_url}/api/admin/settings/voice/preview",
                    headers=headers,
                    json={"voice": "vale"},
                ) as resp:
                    assert resp.status == 502
                    raw = await resp.text()
                    assert hermes_secret not in raw
                assert hermes_srv.voice_live_status["engines"]["gpt-live"]["voice"] == "sol"

                # Subscription auth failure returns 503 without leaking secrets.
                connect_fail_flag["fail"] = False
                engine.preflight_error = SubscriptionAuthError(
                    f"no subscription ({hermes_secret})"
                )
                async with http.post(
                    f"{bridge.base_url}/api/admin/settings/voice/preview",
                    headers=headers,
                    json={"voice": "cove"},
                ) as resp:
                    assert resp.status == 503
                    raw = await resp.text()
                    assert hermes_secret not in raw


async def test_admin_gpt_live_api_key_mode_surfaces_api_voice_catalog_and_cedar() -> None:
    """When Hermes uses an OpenAI API key, Admin diagnostics and voice picker follow it."""
    async with FakeHermesServer(token="tok") as hermes_srv:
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
        cfg = BridgeConfig(
            hermes_base_url=hermes_srv.base_url,
            hermes_session_token="tok",
            hermes_profile="alfred",
            admin_token="admin-tok",
        )
        async with BridgeServer(cfg, host="127.0.0.1", port=0) as bridge:
            headers = {"Authorization": "Bearer admin-tok"}
            async with aiohttp.ClientSession() as http:
                async with http.get(
                    f"{bridge.base_url}/api/admin/overview", headers=headers
                ) as resp:
                    assert resp.status == 200
                    overview = await resp.json()
                    gpt_diag = overview["diagnostics"]["services"]["gpt_live"]
                    assert gpt_diag["ok"] is True
                    assert gpt_diag["auth_mode"] == "api_key"
                    assert gpt_diag["source"] == "OpenAI API key"
                    assert gpt_diag["model"] == "gpt-live-1.2"
                    assert gpt_diag["voice"] == "cedar"
                    voice_ids = [v["id"] for v in overview["gpt_live_voices"]]
                    assert "cedar" in voice_ids
                    assert "marin" in voice_ids


