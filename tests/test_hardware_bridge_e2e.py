"""Unit and end-to-end tests for Milestone 2 hardware bridge readiness (M2-1).

Covers:
- Stateful PCM16 stream resampling (16 kHz XMOS mic -> 24 kHz -> 48 kHz VPE speaker).
- Per-device ``in_rate`` / ``out_rate`` query parameter negotiation & validation on WebSockets.
- Atomic JSON state persistence (``BRIDGE_STATE_PATH``) across ``BridgeServer`` restarts.
- Hardware ``muted`` telemetry reporting without ever leaking secrets or transcripts.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import aiohttp
import numpy as np
import pytest

from hermes_voice_bridge.admin.store import BridgeStateStore
from hermes_voice_bridge.app import BridgeServer
from hermes_voice_bridge.config import BridgeConfig
from hermes_voice_bridge.hermes.models import VoiceLiveEngineStatus, VoiceLiveStatus
from hermes_voice_bridge.voice.audio import (
    AUDIO_SAMPLE_RATE,
    PcmStreamResampler,
    generate_pcm16_tone,
)
from hermes_voice_bridge.voice.engine import (
    LiveVoiceConnection,
    VoiceEngine,
    VoiceSessionContext,
)
from hermes_voice_bridge.voice.frameless_bidi import (
    OutputTranscriptEvent,
    SessionStartedEvent,
    VoiceWireEvent,
)
from tests.harness.fake_hermes import FakeHermesServer


class _HardwareStubConnection(LiveVoiceConnection):
    def __init__(self, session_id: str = "hw_voice_1") -> None:
        self._session_id = session_id
        self._connected = True
        self.received_audio_chunks: list[bytes] = []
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
        self.event_queue.put_nowait(
            OutputTranscriptEvent(text=text, start_ms=0, end_ms=100, item_id="hw_out", raw={})
        )
        self.output_audio_queue.put_nowait(generate_pcm16_tone(100, frequency_hz=440.0))
        return [{"type": "delegation.context.append", "channel": "speakable", "text": text}]

    def send_commentary(self, text: str, delegation_id: str | None = None) -> list[dict[str, Any]]:
        return [{"type": "delegation.context.append", "channel": "commentary", "text": text}]

    def pause_input_audio(self) -> None:
        return None

    def resume_input_audio(self) -> None:
        return None

    async def next_event(self, timeout_s: float | None = None) -> VoiceWireEvent:
        if timeout_s is None:
            return await self.event_queue.get()
        return await asyncio.wait_for(self.event_queue.get(), timeout=timeout_s)

    async def next_output_audio(self, timeout_s: float | None = None) -> bytes:
        if timeout_s is None:
            return await self.output_audio_queue.get()
        return await asyncio.wait_for(self.output_audio_queue.get(), timeout=timeout_s)

    async def close(self) -> None:
        self._connected = False


class _HardwareStubEngine(VoiceEngine):
    def __init__(self) -> None:
        self.connections: list[_HardwareStubConnection] = []

    async def check_preflight(self) -> VoiceLiveEngineStatus:
        return VoiceLiveEngineStatus(
            engine="gpt-live",
            available=True,
            auth="subscription",
            source="ChatGPT subscription",
            model="gpt-live-1.1-codex",
            credentials={"subscription": True, "api_key": False, "nous": False},
        )

    async def connect(self, context: VoiceSessionContext) -> LiveVoiceConnection:
        conn = _HardwareStubConnection(f"hw_voice_{len(self.connections) + 1}")
        self.connections.append(conn)
        conn.event_queue.put_nowait(SessionStartedEvent(session_id=conn.session_id, raw={}))
        # Emit a 100 ms 24 kHz sine clip as downlink reply audio.
        conn.output_audio_queue.put_nowait(generate_pcm16_tone(100, frequency_hz=440.0))
        return conn


def test_pcm_stream_resampler_16k_to_24k_and_24k_to_48k() -> None:
    # Zero-copy pass-through when rates match.
    raw_24k = generate_pcm16_tone(100, sample_rate=24000)
    passthrough = PcmStreamResampler(24000, 24000)
    assert passthrough.resample(raw_24k) is raw_24k

    # Uplink: 16 kHz XMOS mic -> 24 kHz GPT-Live (1.5x samples).
    raw_16k = generate_pcm16_tone(200, frequency_hz=440.0, sample_rate=16000)
    up = PcmStreamResampler(16000, 24000)
    # Split across chunks including an odd byte boundary to verify carry handling.
    out_up = up.resample(raw_16k[:1001]) + up.resample(raw_16k[1001:])
    in_samples = len(raw_16k) // 2
    out_samples = len(out_up) // 2
    assert abs(out_samples - int(in_samples * 1.5)) <= 64
    assert int(np.max(np.abs(np.frombuffer(out_up, dtype="<i2")))) > 3000

    # Downlink: 24 kHz GPT-Live -> 48 kHz Voice PE DAC (2.0x samples).
    down = PcmStreamResampler(24000, 48000)
    out_down = down.resample(raw_24k)
    assert abs((len(out_down) // 2) - (len(raw_24k) // 2) * 2) <= 64
    assert int(np.max(np.abs(np.frombuffer(out_down, dtype="<i2")))) > 3000

    with pytest.raises(ValueError):
        PcmStreamResampler(4000, 24000)
    with pytest.raises(ValueError):
        PcmStreamResampler(24000, 96000)


def test_bridge_state_store_roundtrip_excludes_unpaired_and_secrets(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    store = BridgeStateStore(state_file)
    assert store.load().devices == {}

    saved = store.save(
        devices={
            "vpe-kitchen": {
                "display_name": "Kitchen Voice PE",
                "room_id": "kitchen",
                "paired": True,
                "volume": 65,
                "wake_sensitivity": 0.75,
                "secret_token": "should-never-be-stored",
            },
            "vpe-unpaired": {
                "display_name": "New Speaker",
                "room_id": None,
                "paired": False,
                "volume": 70,
                "wake_sensitivity": 0.5,
            },
        },
        timeouts={"silence_timeout_s": 22.0, "room_inactivity_timeout_s": 2400.0},
    )
    assert saved is True
    raw_text = state_file.read_text(encoding="utf-8")
    assert "should-never-be-stored" not in raw_text
    assert "vpe-unpaired" not in raw_text

    loaded = store.load()
    assert list(loaded.devices.keys()) == ["vpe-kitchen"]
    dev = loaded.devices["vpe-kitchen"]
    assert dev.display_name == "Kitchen Voice PE"
    assert dev.room_id == "kitchen"
    assert dev.volume == 65
    assert dev.wake_sensitivity == 0.75
    assert loaded.silence_timeout_s == 22.0
    assert loaded.room_inactivity_timeout_s == 2400.0


@pytest.mark.asyncio
async def test_device_ws_resampling_and_muted_telemetry_e2e() -> None:
    async with FakeHermesServer(token="test-token") as hermes:
        engine = _HardwareStubEngine()
        config = BridgeConfig(
            hermes_base_url=hermes.base_url,
            hermes_session_token="test-token",
            bridge_host="127.0.0.1",
            admin_token="admin-secret-123",
        )
        async with BridgeServer(config, port=0, voice_engine=engine) as server:
            headers = {"Authorization": "Bearer admin-secret-123"}
            async with aiohttp.ClientSession() as session:
                # Reject out-of-range sample rates cleanly with 400.
                async with session.get(
                    f"{server.base_url}/ws/device/bad-rate?in_rate=4000"
                ) as bad_resp:
                    assert bad_resp.status == 400

                # Connect a Voice PE device requesting 16 kHz uplink and 48 kHz downlink.
                ws_url = (
                    server.base_url.replace("http://", "ws://", 1)
                    + "/ws/device/vpe-kitchen?name=Kitchen%20VPE&in_rate=16000&out_rate=48000"
                )
                async with session.ws_connect(ws_url) as ws:
                    # Pair and assign to kitchen via admin API.
                    async with session.post(
                        f"{server.base_url}/api/admin/devices/vpe-kitchen/pair",
                        headers=headers,
                        json={"room_id": "kitchen", "display_name": "Kitchen VPE"},
                    ) as resp:
                        assert resp.status == 200

                    # Send hardware muted telemetry and verify admin API reflects it.
                    await ws.send_json(
                        {
                            "type": "device_telemetry",
                            "state": "idle",
                            "capture_mode": "idle",
                            "volume": 55,
                            "wake_sensitivity": 0.5,
                            "muted": True,
                        }
                    )
                    await asyncio.sleep(0.05)
                    async with session.get(
                        f"{server.base_url}/api/admin/devices", headers=headers
                    ) as resp:
                        data = await resp.json()
                        dev = next(d for d in data["devices"] if d["device_id"] == "vpe-kitchen")
                        assert dev["muted"] is True
                        assert dev["volume"] == 55
                        assert dev["cloud_mic_state"] == "not_sending"

                    # Unmute, wake, and push 200 ms of 16 kHz PCM16 audio.
                    await ws.send_json({"type": "device_telemetry", "muted": False})
                    await ws.send_json({"type": "wake"})
                    pcm_16k = generate_pcm16_tone(200, frequency_hz=440.0, sample_rate=16000)
                    await ws.send_bytes(pcm_16k)

                    # Expect resampled 48 kHz downlink binary PCM16 from the bridge.
                    downlink_bytes = bytearray()
                    deadline = asyncio.get_running_loop().time() + 3.0
                    while asyncio.get_running_loop().time() < deadline and len(downlink_bytes) < 4000:
                        msg = await ws.receive(timeout=1.0)
                        if msg.type == aiohttp.WSMsgType.BINARY:
                            downlink_bytes.extend(msg.data)

                    # 100 ms at 48 kHz mono PCM16 = 9600 bytes (allow minor filter delay).
                    assert len(downlink_bytes) >= 7000
                    assert engine.connections, "Expected VoiceEngine.connect to be invoked"
                    uplink_total = sum(len(c) for c in engine.connections[0].received_audio_chunks)
                    # 200 ms at 16 kHz (6400 B) resampled to 24 kHz (~9600 B).
                    assert uplink_total >= 8000


@pytest.mark.asyncio
async def test_bridge_state_persistence_survives_server_restart(tmp_path: Path) -> None:
    state_file = tmp_path / "bridge-state.json"
    async with FakeHermesServer(token="test-token") as hermes:
        config = BridgeConfig(
            hermes_base_url=hermes.base_url,
            hermes_session_token="test-token",
            bridge_host="127.0.0.1",
            admin_token="admin-secret-123",
            bridge_state_path=str(state_file),
        )
        headers = {"Authorization": "Bearer admin-secret-123"}

        # First server boot: connect, pair, assign room, tune volume/sensitivity/timeouts.
        async with BridgeServer(config, port=0, voice_engine=_HardwareStubEngine()) as server1:
            async with aiohttp.ClientSession() as session:
                ws_url = (
                    server1.base_url.replace("http://", "ws://", 1)
                    + "/ws/device/vpe-office?name=Office%20VPE"
                )
                async with session.ws_connect(ws_url):
                    async with session.post(
                        f"{server1.base_url}/api/admin/devices/vpe-office/pair",
                        headers=headers,
                        json={"room_id": "office", "display_name": "Office VPE"},
                    ) as resp:
                        assert resp.status == 200
                    async with session.post(
                        f"{server1.base_url}/api/admin/devices/vpe-office/volume",
                        headers=headers,
                        json={"volume": 42},
                    ) as resp:
                        assert resp.status == 200
                    async with session.post(
                        f"{server1.base_url}/api/admin/devices/vpe-office/wake-sensitivity",
                        headers=headers,
                        json={"wake_sensitivity": 0.85},
                    ) as resp:
                        assert resp.status == 200
                    async with session.post(
                        f"{server1.base_url}/api/admin/settings/timeouts",
                        headers=headers,
                        json={"silence_timeout_s": 25.0, "room_inactivity_timeout_s": 3600.0},
                    ) as resp:
                        assert resp.status == 200

        assert state_file.is_file()
        persisted_json = json.loads(state_file.read_text(encoding="utf-8"))
        assert "admin-secret-123" not in json.dumps(persisted_json)
        assert "test-token" not in json.dumps(persisted_json)

        # Second server boot: verify persisted device & timeouts are restored immediately,
        # and reconnecting device automatically receives synced room/volume/sensitivity.
        async with BridgeServer(config, port=0, voice_engine=_HardwareStubEngine()) as server2:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{server2.base_url}/api/admin/overview?diagnostics=0", headers=headers
                ) as resp:
                    assert resp.status == 200
                    overview = await resp.json()
                    assert overview["timeouts"]["silence_timeout_s"] == 25.0
                    assert overview["timeouts"]["room_inactivity_timeout_s"] == 3600.0
                    assert len(overview["devices"]) == 1
                    dev = overview["devices"][0]
                    assert dev["device_id"] == "vpe-office"
                    assert dev["room_id"] == "office"
                    assert dev["paired"] is True
                    assert dev["connected"] is False
                    assert dev["volume"] == 42
                    assert dev["wake_sensitivity"] == 0.85

                # Reconnect device without paired=true; server-authoritative pairing restores it.
                ws_url2 = (
                    server2.base_url.replace("http://", "ws://", 1)
                    + "/ws/device/vpe-office?name=Office%20VPE"
                )
                async with session.ws_connect(ws_url2) as ws2:
                    commands: dict[str, dict[str, Any]] = {}
                    for _ in range(5):
                        try:
                            msg = await ws2.receive_json(timeout=0.5)
                        except asyncio.TimeoutError:
                            break
                        if msg.get("type") == "admin_command":
                            commands[msg["command"]] = msg
                    assert commands["assign_room"]["room_id"] == "office"
                    assert commands["set_volume"]["volume"] == 42
                    assert commands["set_wake_sensitivity"]["wake_sensitivity"] == 0.85


def test_haos_addon_options_translation(tmp_path: Path) -> None:
    import importlib.util

    addon_run = Path(__file__).resolve().parent.parent / "hermes_voice_bridge" / "run.py"
    spec = importlib.util.spec_from_file_location("hermes_addon_run", addon_run)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    opts_file = tmp_path / "options.json"
    opts_file.write_text(
        json.dumps(
            {
                "hermes_base_url": "https://hermes.hollinger.asia",
                "hermes_session_token": "tok-123",
                "hermes_profile": "default",
                "admin_token": "adm-456",
                "silence_timeout_s": 20,
                "room_inactivity_timeout_s": 2400,
                "inject_developer_persona": True,
                "log_level": "INFO",
            }
        ),
        encoding="utf-8",
    )
    loaded = mod.load_options(opts_file)
    env = mod.build_env(loaded, base_env={})
    assert env["BRIDGE_HOST"] == "0.0.0.0"
    assert env["BRIDGE_PORT"] == "8765"
    assert env["BRIDGE_STATE_PATH"] == "/data/state.json"
    assert env["HERMES_BASE_URL"] == "https://hermes.hollinger.asia"
    assert env["HERMES_SESSION_TOKEN"] == "tok-123"
    assert env["HERMES_PROFILE"] == "default"
    assert env["ADMIN_TOKEN"] == "adm-456"
    assert env["SILENCE_TIMEOUT_S"] == "20"
    assert env["ROOM_INACTIVITY_TIMEOUT_S"] == "2400"
    assert env["INJECT_DEVELOPER_PERSONA"] == "true"
    cfg = BridgeConfig.from_env(env)
    assert cfg.bridge_state_path == "/data/state.json"
    assert cfg.silence_timeout_s == 20.0
    assert cfg.room_inactivity_timeout_s == 2400.0


@pytest.mark.asyncio
async def test_admin_ui_ha_ingress_path_rewriting_and_origin_guard() -> None:
    from aiohttp.test_utils import make_mocked_request

    from hermes_voice_bridge.admin.auth import AdminAuthManager

    async with FakeHermesServer(token="test-token") as hermes:
        config = BridgeConfig(
            hermes_base_url=hermes.base_url,
            hermes_session_token="test-token",
            bridge_host="127.0.0.1",
            admin_token="admin-secret-123",
        )
        async with BridgeServer(config, port=0, voice_engine=_HardwareStubEngine()) as server:
            async with aiohttp.ClientSession() as session:
                ingress_prefix = "/api/hassio_ingress/abc123_XYZ"
                for path in ("/", "/admin"):
                    async with session.get(
                        f"{server.base_url}{path}",
                        headers={"X-Ingress-Path": ingress_prefix},
                    ) as resp:
                        assert resp.status == 200
                        body = await resp.text()
                        assert f'<meta name="hvb-base-path" content="{ingress_prefix}" />' in body
                        assert f'"{ingress_prefix}/admin/static/app.js"' in body
                        assert f'"{ingress_prefix}/admin/static/styles.css"' in body
                        assert f'"{ingress_prefix}/api/admin/auth/login"' in body

                # Malicious / traversal X-Ingress-Path is ignored cleanly.
                async with session.get(
                    f"{server.base_url}/admin",
                    headers={"X-Ingress-Path": "/api/../evil\"<script>"},
                ) as bad_resp:
                    assert bad_resp.status == 200
                    body = await bad_resp.text()
                    assert "hvb-base-path" not in body
                    assert '"/admin/static/app.js"' in body

    class _FakeTransport:
        def __init__(self, ip: str) -> None:
            self._ip = ip

        def get_extra_info(self, name: str, default: Any = None) -> Any:
            if name == "peername":
                return (self._ip, 12345)
            return default

    auth = AdminAuthManager("admin-secret-123")
    # HA Supervisor Ingress proxy IP (172.30.32.2) with matching X-Forwarded-Host is allowed.
    ingress_req = make_mocked_request(
        "POST",
        "/api/admin/devices/d1/volume",
        headers={
            "Host": "172.30.32.1:8765",
            "Origin": "https://homeassistant.hollinger.asia",
            "X-Ingress-Path": "/api/hassio_ingress/tok",
            "X-Forwarded-Host": "homeassistant.hollinger.asia",
        },
        transport=_FakeTransport("172.30.32.2"),  # type: ignore[arg-type]
    )
    assert auth.verify_origin(ingress_req) is True

    # Non-Supervisor client spoofing X-Ingress-Path is rejected.
    spoof_req = make_mocked_request(
        "POST",
        "/api/admin/devices/d1/volume",
        headers={
            "Host": "10.203.203.10:8765",
            "Origin": "https://evil.example",
            "X-Ingress-Path": "/api/hassio_ingress/tok",
            "X-Forwarded-Host": "evil.example",
        },
        transport=_FakeTransport("10.203.203.99"),  # type: ignore[arg-type]
    )
    assert auth.verify_origin(spoof_req) is False


@pytest.mark.asyncio
async def test_in_ui_hermes_settings_live_update_and_restart_persistence(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    headers = {"Authorization": "Bearer admin-secret-123"}
    secret_tok = "live-hermes-secret-xyz-999"

    async with FakeHermesServer(token=secret_tok) as hermes:
        # Boot with broken default URL and no token (simulating fresh HAOS add-on install).
        initial_cfg = BridgeConfig(
            hermes_base_url="http://127.0.0.1:1",
            hermes_session_token="",
            bridge_host="127.0.0.1",
            admin_token="admin-secret-123",
            bridge_state_path=str(state_file),
        )
        async with BridgeServer(initial_cfg, port=0) as server1:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{server1.base_url}/api/admin/settings/hermes", headers=headers
                ) as resp:
                    assert resp.status == 200
                    body = await resp.json()
                    assert body["hermes"]["hermes_session_token_configured"] is False

                # Save real Hermes URL, profile, and write-only token via UI API.
                async with session.post(
                    f"{server1.base_url}/api/admin/settings/hermes",
                    headers=headers,
                    json={
                        "hermes_base_url": hermes.base_url,
                        "hermes_profile": "home",
                        "hermes_session_token": secret_tok,
                        "inject_developer_persona": False,
                    },
                ) as resp:
                    assert resp.status == 200
                    raw_text = await resp.text()
                    assert secret_tok not in raw_text
                    data = json.loads(raw_text)
                    assert data["hermes"]["hermes_base_url"] == hermes.base_url
                    assert data["hermes"]["hermes_profile"] == "home"
                    assert data["hermes"]["inject_developer_persona"] is False
                    assert data["hermes"]["hermes_session_token_configured"] is True
                    assert data["diagnostics"]["services"]["hermes"]["ok"] is True
                    assert data["diagnostics"]["services"]["gpt_live"]["ok"] is True

        # state.json never contains the secret; sibling hermes-secrets.json has mode 0600.
        assert secret_tok not in state_file.read_text(encoding="utf-8")
        secrets_file = tmp_path / "hermes-secrets.json"
        assert secrets_file.is_file()
        assert (secrets_file.stat().st_mode & 0o777) == 0o600

        # Restart with blank env config: persisted URL, profile, persona, and token auto-restore.
        async with BridgeServer(initial_cfg, port=0) as server2:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{server2.base_url}/api/admin/overview", headers=headers
                ) as resp:
                    assert resp.status == 200
                    raw_text = await resp.text()
                    assert secret_tok not in raw_text
                    overview = json.loads(raw_text)
                    assert overview["hermes"]["hermes_base_url"] == hermes.base_url
                    assert overview["hermes"]["hermes_profile"] == "home"
                    assert overview["hermes"]["inject_developer_persona"] is False
                    assert overview["hermes"]["hermes_session_token_configured"] is True
                    assert overview["diagnostics"]["services"]["hermes"]["ok"] is True
                    assert overview["diagnostics"]["services"]["gpt_live"]["ok"] is True


@pytest.mark.asyncio
async def test_onboarding_identify_wake_test_and_custom_wake_word_library(tmp_path: Path) -> None:
    import base64

    state_file = tmp_path / "state.json"
    headers = {"Authorization": "Bearer admin-secret-123"}
    engine = _HardwareStubEngine()

    async with FakeHermesServer(token="test-token") as hermes:
        cfg = BridgeConfig(
            hermes_base_url=hermes.base_url,
            hermes_session_token="test-token",
            bridge_host="127.0.0.1",
            admin_token="admin-secret-123",
            bridge_state_path=str(state_file),
        )
        async with BridgeServer(cfg, port=0, voice_engine=engine) as server:
            async with aiohttp.ClientSession() as session:
                ws_url = (
                    server.base_url.replace("http://", "ws://", 1)
                    + "/ws/device/vpe-lr?name=Living%20Room%20VPE"
                )
                admin_ws_url = (
                    server.base_url.replace("http://", "ws://", 1) + "/ws/admin"
                )
                async with (
                    session.ws_connect(ws_url) as dev_ws,
                    session.ws_connect(admin_ws_url, headers=headers) as admin_ws,
                ):
                    # Drain initial snapshot on admin WS.
                    snap = await admin_ws.receive_json(timeout=2.0)
                    assert snap["type"] == "snapshot"

                    # Pair with Hey Hermes wake word.
                    async with session.post(
                        f"{server.base_url}/api/admin/devices/vpe-lr/pair",
                        headers=headers,
                        json={"room_id": "living-room", "wake_word_id": "hey_hermes"},
                    ) as resp:
                        assert resp.status == 200
                        body = await resp.json()
                        assert body["device"]["wake_word_id"] == "hey_hermes"

                    # Trigger identify (beep + LED flash) and wake-test mode.
                    async with session.post(
                        f"{server.base_url}/api/admin/devices/vpe-lr/identify",
                        headers=headers,
                        json={},
                    ) as resp:
                        assert resp.status == 200
                        assert (await resp.json())["delivered"] is True

                    async with session.post(
                        f"{server.base_url}/api/admin/devices/vpe-lr/wake-test/start",
                        headers=headers,
                        json={},
                    ) as resp:
                        assert resp.status == 200
                        assert (await resp.json())["device"]["wake_test_active"] is True

                    # Device receives pair, set_wake_word, identify, and wake_test commands.
                    seen_cmds: list[str] = []
                    for _ in range(10):
                        msg = await dev_ws.receive_json(timeout=1.0)
                        if msg.get("type") == "admin_command":
                            seen_cmds.append(msg["command"])
                            if len(seen_cmds) >= 4:
                                break
                    assert "set_wake_word" in seen_cmds
                    assert "identify" in seen_cmds
                    assert "wake_test" in seen_cmds

                    # Device reports wake_test_detected -> broadcast on /ws/admin without opening GPT-Live.
                    await dev_ws.send_json(
                        {
                            "type": "wake_test_detected",
                            "wake_word": "Hey Hermes",
                            "wake_word_id": "hey_hermes",
                        }
                    )
                    heard_event = None
                    for _ in range(10):
                        msg = await admin_ws.receive_json(timeout=1.0)
                        if msg.get("type") == "wake_test_detected":
                            heard_event = msg
                            break
                    assert heard_event is not None
                    assert heard_event["device_id"] == "vpe-lr"
                    assert heard_event["wake_word"] == "Hey Hermes"
                    assert len(engine.connections) == 0

                    # Upload a custom microWakeWord v2 model (.json + valid TFL3 header).
                    fake_tflite = b"\x20\x00\x00\x00TFL3" + (b"\x00" * 64)
                    manifest = {
                        "type": "micro",
                        "version": 2,
                        "wake_word": "Yo Ari",
                        "micro": {
                            "probability_cutoff": 0.91,
                            "sliding_window_size": 5,
                            "tensor_arena_size": 30000,
                        },
                    }
                    # Reject invalid TFLite bytes.
                    async with session.post(
                        f"{server.base_url}/api/admin/wake-words",
                        headers=headers,
                        json={
                            "manifest": manifest,
                            "tflite_b64": base64.b64encode(b"not-a-tflite-file!!").decode(),
                        },
                    ) as bad_resp:
                        assert bad_resp.status == 400

                    # Upload valid custom model.
                    async with session.post(
                        f"{server.base_url}/api/admin/wake-words",
                        headers=headers,
                        json={
                            "manifest": manifest,
                            "tflite_b64": base64.b64encode(fake_tflite).decode(),
                        },
                    ) as up_resp:
                        assert up_resp.status == 201
                        up_data = await up_resp.json()
                        assert up_data["model"]["id"] == "yo_ari"
                        assert up_data["model"]["model_url"] == "/api/wake-words/yo_ari/model.tflite"

                    # Download endpoint serves exact TFLite weights for ESP32 HTTP client.
                    async with session.get(
                        f"{server.base_url}/api/wake-words/yo_ari/model.tflite"
                    ) as dl_resp:
                        assert dl_resp.status == 200
                        assert await dl_resp.read() == fake_tflite

                    # Switch speaker to the custom wake word and verify command payload.
                    async with session.post(
                        f"{server.base_url}/api/admin/devices/vpe-lr/wake-word",
                        headers=headers,
                        json={"wake_word_id": "yo_ari"},
                    ) as sw_resp:
                        assert sw_resp.status == 200
                    sw_cmd = await dev_ws.receive_json(timeout=1.0)
                    assert sw_cmd["command"] == "set_wake_word"
                    assert sw_cmd["wake_word_id"] == "yo_ari"
                    assert sw_cmd["model_url"] == "/api/wake-words/yo_ari/model.tflite"
                    assert sw_cmd["tensor_arena_size"] == 30000

        # Restart bridge and confirm custom wake word + device wake_word_id persist.
        async with BridgeServer(cfg, port=0, voice_engine=_HardwareStubEngine()) as server2:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{server2.base_url}/api/admin/overview?diagnostics=0", headers=headers
                ) as resp:
                    assert resp.status == 200
                    ov = await resp.json()
                    assert any(w["id"] == "yo_ari" for w in ov["wake_words"])
                    assert ov["devices"][0]["wake_word_id"] == "yo_ari"


@pytest.mark.asyncio
async def test_custom_alfred_voice_persona_live_edit_persistence_and_reset(
    tmp_path: Path,
) -> None:
    """Verify default Alfred persona, live custom edit + restart persistence, and reset."""
    state_path = tmp_path / "state.json"
    admin_token = "persona-admin-token"
    headers = {"Authorization": f"Bearer {admin_token}"}
    custom_prompt = "You are Alfred, master of the wine cellar and espresso bar, voice of Hermes."

    async with FakeHermesServer() as hermes:
        cfg = BridgeConfig(
            hermes_base_url=hermes.base_url,
            hermes_session_token=hermes.token,
            admin_token=admin_token,
            bridge_state_path=str(state_path),
        )
        async with BridgeServer(cfg, port=0, voice_engine=_HardwareStubEngine()) as server:
            async with aiohttp.ClientSession() as session:
                # 1. Default prompt is Michael Caine's Alfred with household examples.
                async with session.get(
                    f"{server.base_url}/api/admin/settings/hermes", headers=headers
                ) as resp:
                    assert resp.status == 200
                    data = (await resp.json())["hermes"]
                    assert data["developer_persona_is_custom"] is False
                    assert "Alfred" in data["developer_persona"]
                    assert "pantry inventory" in data["developer_persona"]
                    assert "wine fridge" in data["developer_persona"]

                # 2. Save custom voice instructions live.
                async with session.post(
                    f"{server.base_url}/api/admin/settings/hermes?diagnostics=0",
                    headers=headers,
                    json={"developer_persona": custom_prompt},
                ) as resp:
                    assert resp.status == 200
                    updated = (await resp.json())["hermes"]
                    assert updated["developer_persona_is_custom"] is True
                    assert updated["developer_persona"] == custom_prompt

        # 3. Restart bridge -> custom instructions persist cleanly.
        async with BridgeServer(cfg, port=0, voice_engine=_HardwareStubEngine()) as server2:
            assert server2.config.developer_persona == custom_prompt
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{server2.base_url}/api/admin/settings/hermes", headers=headers
                ) as resp:
                    assert resp.status == 200
                    persisted = (await resp.json())["hermes"]
                    assert persisted["developer_persona_is_custom"] is True
                    assert persisted["developer_persona"] == custom_prompt

                # 4. Reset to default via empty string.
                async with session.post(
                    f"{server2.base_url}/api/admin/settings/hermes?diagnostics=0",
                    headers=headers,
                    json={"developer_persona": ""},
                ) as resp:
                    assert resp.status == 200
                    reset = (await resp.json())["hermes"]
                    assert reset["developer_persona_is_custom"] is False
                    assert "Michael Caine" in reset["developer_persona"]


def test_voice_pe_firmware_on_alert_uses_valid_upstream_sound_id() -> None:
    """Voice PE on_alert must use upstream audio_file ID ``error_cloud_expired`` (not ``*_sound``)."""
    base_yaml = (
        Path(__file__).resolve().parent.parent / "firmware" / "voice-pe" / "voice-pe-base.yaml"
    ).read_text(encoding="utf-8")
    assert 'sound_file: "error_cloud_expired"' in base_yaml
    assert "error_cloud_expired_sound" not in base_yaml






