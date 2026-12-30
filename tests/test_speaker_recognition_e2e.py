"""Offline unit and end-to-end tests for Milestone 4 (#20):
- Built-in ``Hey Alfred`` wake word
- Local CPU Household Speaker Recognition (embedding-only 0600 persistence, zero audio saved)
- Enrollment via browser PCM16 and physical Voice PE ``local_capture`` (zero cloud audio)
- Live voice call ``voice_context`` speaker estimate (explicitly NOT authentication/Approval)
- Opt-in Guest access isolation blocking Hermes Delegation on unknown voices
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import stat
from pathlib import Path
from typing import Any

import aiohttp
import numpy as np
import pytest

from hermes_voice_bridge.app import BridgeServer
from hermes_voice_bridge.config import BridgeConfig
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
from hermes_voice_bridge.voice.speaker_id import HouseholdSpeakerMatcher
from tests.harness.fake_hermes import FakeHermesServer


class _SpectralStubBackend:
    """Deterministic offline SpeakerEmbeddingBackend mapping dominant pitch to orthogonal vectors.

    - ~160 Hz (low voice, e.g. Tarkil) -> [1, 0, 0, 0]
    - ~320 Hz (higher voice, e.g. Wife) -> [0, 1, 0, 0]
    - ~640 Hz (stranger / guest) -> [0, 0, 1, 0]
    """

    @property
    def model_name(self) -> str:
        return "stub-spectral-speakernet"

    @property
    def is_ready(self) -> bool:
        return True

    async def ensure_ready(self) -> None:
        return None

    async def extract_embedding(self, pcm16_bytes: bytes, sample_rate: int = 16000) -> np.ndarray:
        usable = len(pcm16_bytes) - (len(pcm16_bytes) % 2)
        samples = np.frombuffer(pcm16_bytes[:usable], dtype="<i2").astype(np.float32) / 32768.0
        spectrum = np.abs(np.fft.rfft(samples))
        freqs = np.fft.rfftfreq(len(samples), d=1.0 / float(sample_rate))
        dominant_hz = float(freqs[int(np.argmax(spectrum))]) if len(spectrum) else 0.0
        if dominant_hz < 240.0:
            vec = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        elif dominant_hz < 480.0:
            vec = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
        else:
            vec = np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32)
        return vec / float(np.linalg.norm(vec))


class _SpeakerTestConnection(LiveVoiceConnection):
    def __init__(self, session_id: str = "spk_voice_1") -> None:
        self._session_id = session_id
        self._connected = True
        self.received_audio_chunks: list[bytes] = []
        self.speakables: list[tuple[str, str | None]] = []
        self.commentaries: list[tuple[str, str | None]] = []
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

    def send_audio(self, pcm_bytes: bytes) -> int:
        if self._connected and pcm_bytes:
            self.received_audio_chunks.append(pcm_bytes)
            return len(pcm_bytes)
        return 0

    def push_input_audio(self, pcm_bytes: bytes, *, pad_tail: bool = False) -> int:
        return self.send_audio(pcm_bytes)

    def pause_input_audio(self) -> None:
        return None

    def resume_input_audio(self) -> None:
        return None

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
            OutputTranscriptEvent(text=text, start_ms=0, end_ms=100, item_id="spk_out", raw={})
        )
        self.output_audio_queue.put_nowait(generate_pcm16_tone(100, frequency_hz=440.0))
        return [{"type": "delegation.context.append", "channel": "speakable", "text": text}]

    def send_commentary(self, text: str, delegation_id: str | None = None) -> list[dict[str, Any]]:
        self.commentaries.append((text, delegation_id))
        return [{"type": "delegation.context.append", "channel": "commentary", "text": text}]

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


class _SpeakerTestEngine(VoiceEngine):
    def __init__(self) -> None:
        self.connections: list[_SpeakerTestConnection] = []

    async def check_preflight(self) -> VoiceLiveStatus:
        return VoiceLiveStatus(
            ok=True,
            selected_engine="gpt_live",
            engines={"gpt_live": VoiceLiveEngineStatus(available=True, auth="subscription")},
            raw={"ok": True},
        )

    async def connect(self, context: VoiceSessionContext) -> LiveVoiceConnection:
        conn = _SpeakerTestConnection(session_id=f"spk_voice_{len(self.connections) + 1}")
        conn.event_queue.put_nowait(
            SessionStartedEvent(
                session_id=conn.session_id,
                raw={},
            )
        )
        self.connections.append(conn)
        return conn


@pytest.mark.asyncio
async def test_hey_alfred_builtin_and_local_speaker_enrollment_and_persistence(
    tmp_path: Path,
) -> None:
    """Verify Hey Alfred built-in wake word, browser + Voice PE local_capture enrollment,
    zero cloud audio / zero audio files on disk, 0600 embedding persistence, and test endpoint."""
    state_path = tmp_path / "state.json"
    speakers_path = tmp_path / "speakers.json"
    admin_token = "test-admin-secret-m4"
    headers = {"Authorization": f"Bearer {admin_token}"}

    tarkil_pcm_16k = generate_pcm16_tone(1200, sample_rate=16000, frequency_hz=160.0)
    wife_pcm_16k = generate_pcm16_tone(1200, sample_rate=16000, frequency_hz=320.0)
    guest_pcm_16k = generate_pcm16_tone(1200, sample_rate=16000, frequency_hz=640.0)
    silent_pcm_16k = bytes(16000 * 2)  # 1s of pure zeros

    async with FakeHermesServer() as hermes:
        cfg = BridgeConfig(
            hermes_base_url=hermes.base_url,
            hermes_session_token=hermes.token,
            admin_token=admin_token,
            bridge_state_path=str(state_path),
        )
        engine = _SpeakerTestEngine()
        matcher = HouseholdSpeakerMatcher(
            storage_path=speakers_path, backend=_SpectralStubBackend()
        )
        async with BridgeServer(
            cfg, port=0, voice_engine=engine, speaker_matcher=matcher
        ) as server:
            async with aiohttp.ClientSession() as session:
                # 1. Overview exposes Hey Alfred built-in wake word and speaker_recognition snapshot.
                async with session.get(
                    f"{server.base_url}/api/admin/overview?diagnostics=0", headers=headers
                ) as resp:
                    assert resp.status == 200
                    ov = await resp.json()
                    ww_ids = [w["id"] for w in ov["wake_words"]]
                    assert "hey_alfred" in ww_ids
                    assert ov["speaker_recognition"]["settings"]["enabled"] is False
                    assert ov["speaker_recognition"]["members"] == []

                # 2. Add Tarkil and Wife household members.
                async with session.post(
                    f"{server.base_url}/api/admin/speakers/members",
                    headers=headers,
                    json={"display_name": "Tarkil", "hermes_profile": "butler"},
                ) as resp:
                    assert resp.status == 201
                    data = await resp.json()
                    assert data["member"]["member_id"] == "tarkil"
                    assert data["member"]["hermes_profile"] == "butler"

                async with session.post(
                    f"{server.base_url}/api/admin/speakers/members",
                    headers=headers,
                    json={"display_name": "Wife"},
                ) as resp:
                    assert resp.status == 201

                # 3. Reject silent browser audio sample.
                async with session.post(
                    f"{server.base_url}/api/admin/speakers/members/tarkil/enroll",
                    headers=headers,
                    json={
                        "pcm16_b64": base64.b64encode(silent_pcm_16k).decode(),
                        "sample_rate": 16000,
                    },
                ) as resp:
                    assert resp.status == 400

                # 4. Enroll Tarkil from browser PCM16.
                async with session.post(
                    f"{server.base_url}/api/admin/speakers/members/tarkil/enroll",
                    headers=headers,
                    json={
                        "pcm16_b64": base64.b64encode(tarkil_pcm_16k).decode(),
                        "sample_rate": 16000,
                    },
                ) as resp:
                    assert resp.status == 200
                    enrolled = await resp.json()
                    assert enrolled["member"]["sample_count"] == 1
                    assert enrolled["member"]["enrolled"] is True

                # 5. Connect a simulated Voice PE speaker and enroll Wife via physical local_capture.
                async with session.ws_connect(
                    f"{server.base_url.replace('http', 'ws', 1)}/ws/device/vpe-living"
                    "?name=Living%20Room%20VPE&room_id=living&paired=true&in_rate=16000&out_rate=48000"
                ) as dev_ws:
                    # Drain initial sync commands (assign_room, set_volume, set_wake_sensitivity, set_wake_word)
                    # Wait briefly if any arrived on first connect (new device has none unless reconnecting).
                    async def _sim_device_capture() -> list[dict[str, Any]]:
                        received_cmds: list[dict[str, Any]] = []
                        while True:
                            msg = await dev_ws.receive_json(timeout=2.0)
                            received_cmds.append(msg)
                            if (
                                msg.get("type") == "admin_command"
                                and msg.get("command") == "local_capture"
                                and msg.get("active") is True
                            ):
                                await dev_ws.send_json(
                                    {
                                        "type": "device_telemetry",
                                        "state": "listening",
                                        "capture_mode": "local_bridge_only",
                                    }
                                )
                                # Stream 16 kHz local audio in chunks, then finish.
                                for i in range(0, len(wife_pcm_16k), 3200):
                                    await dev_ws.send_bytes(wife_pcm_16k[i : i + 3200])
                                await dev_ws.send_json({"type": "local_capture_done"})
                                # Receive the final active=False stop command.
                                stop_msg = await dev_ws.receive_json(timeout=2.0)
                                received_cmds.append(stop_msg)
                                return received_cmds

                    sim_task = asyncio.create_task(_sim_device_capture())
                    async with session.post(
                        f"{server.base_url}/api/admin/speakers/members/wife/enroll",
                        headers=headers,
                        json={"device_id": "vpe-living", "duration_ms": 2000},
                    ) as resp:
                        assert resp.status == 200
                        wife_res = await resp.json()
                        assert wife_res["member"]["sample_count"] == 1

                    cmds = await sim_task
                    assert any(
                        c.get("command") == "local_capture" and c.get("active") is True
                        for c in cmds
                    )
                    assert any(
                        c.get("command") == "local_capture" and c.get("active") is False
                        for c in cmds
                    )
                    # ZERO cloud voice connections were opened during local_capture!
                    assert len(engine.connections) == 0

                # 6. Enable speaker recognition + Guest access isolation and test live matching.
                async with session.post(
                    f"{server.base_url}/api/admin/speakers/settings",
                    headers=headers,
                    json={"enabled": True, "threshold": 0.60, "guest_isolation": True},
                ) as resp:
                    assert resp.status == 200

                # Test Tarkil match
                async with session.post(
                    f"{server.base_url}/api/admin/speakers/test",
                    headers=headers,
                    json={
                        "pcm16_b64": base64.b64encode(tarkil_pcm_16k).decode(),
                        "sample_rate": 16000,
                    },
                ) as resp:
                    assert resp.status == 200
                    m = (await resp.json())["match"]
                    assert m["matched"] is True
                    assert m["member_id"] == "tarkil"
                    assert m["display_name"] == "Tarkil"
                    assert m["confidence"] >= 0.99
                    assert m["guest_access"] is False

                # Test Guest (unknown voice)
                async with session.post(
                    f"{server.base_url}/api/admin/speakers/test",
                    headers=headers,
                    json={
                        "pcm16_b64": base64.b64encode(guest_pcm_16k).decode(),
                        "sample_rate": 16000,
                    },
                ) as resp:
                    assert resp.status == 200
                    m = (await resp.json())["match"]
                    assert m["matched"] is False
                    assert m["guest_access"] is True
                    assert m["reason"] == "below_threshold"

        # 7. Verify 0600 permissions, zero audio files written, and full persistence on restart.
        assert speakers_path.is_file()
        mode = stat.S_IMODE(os.stat(speakers_path).st_mode)
        assert mode == 0o600
        # Zero WAV/PCM recordings anywhere in tmp_path
        all_files = [p.name for p in tmp_path.rglob("*") if p.is_file()]
        assert not any(name.endswith((".wav", ".pcm", ".raw", ".ogg", ".mp3")) for name in all_files)

        raw_store = json.loads(speakers_path.read_text(encoding="utf-8"))
        assert raw_store["settings"]["enabled"] is True
        assert raw_store["settings"]["guest_isolation"] is True
        assert set(raw_store["members"].keys()) == {"tarkil", "wife"}

        # Restart with a fresh matcher reading speakers.json
        matcher2 = HouseholdSpeakerMatcher(
            storage_path=speakers_path, backend=_SpectralStubBackend()
        )
        assert matcher2.is_active is True
        res_wife = await matcher2.identify(wife_pcm_16k, sample_rate=16000)
        assert res_wife.matched is True
        assert res_wife.member_id == "wife"


@pytest.mark.asyncio
async def test_live_call_speaker_context_and_guest_isolation_e2e(tmp_path: Path) -> None:
    """Verify live voice calls inject non-auth speaker estimate into voice_context for enrolled
    Household members and block Hermes Delegation completely when Guest access activates."""
    speakers_path = tmp_path / "speakers.json"
    tarkil_pcm_24k = generate_pcm16_tone(1200, sample_rate=24000, frequency_hz=160.0)
    guest_pcm_24k = generate_pcm16_tone(1200, sample_rate=24000, frequency_hz=640.0)

    matcher = HouseholdSpeakerMatcher(
        storage_path=speakers_path, backend=_SpectralStubBackend()
    )
    matcher.upsert_member(display_name="Tarkil", hermes_profile="butler")
    await matcher.enroll_sample(
        "tarkil",
        generate_pcm16_tone(1200, sample_rate=16000, frequency_hz=160.0),
        sample_rate=16000,
    )
    matcher.update_settings(enabled=True, threshold=0.60, guest_isolation=True)

    async with FakeHermesServer() as hermes:
        cfg = BridgeConfig(
            hermes_base_url=hermes.base_url,
            hermes_session_token=hermes.token,
            bridge_state_path=str(tmp_path / "state.json"),
        )
        engine = _SpeakerTestEngine()
        async with BridgeServer(
            cfg,
            port=0,
            voice_engine=engine,
            speaker_matcher=matcher,
            delegation_settle_s=0.05,
            delegation_hold_max_s=0.2,
        ) as server:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(server.ws_url("living")) as ws:
                    await ws.receive_json(timeout=1.0)  # initial state
                    await ws.send_json({"type": "wake"})

                    # Wait until voice connection is established
                    for _ in range(30):
                        if engine.connections:
                            break
                        await asyncio.sleep(0.02)
                    assert len(engine.connections) == 1
                    conn = engine.connections[0]

                    # Turn 1: Tarkil speaks -> matched -> delegated to Hermes with voice_context note
                    await ws.send_bytes(tarkil_pcm_24k)
                    await asyncio.sleep(0.05)
                    conn.event_queue.put_nowait(
                        InputTranscriptEvent(text="Check my calendar", start_ms=0, end_ms=500, item_id="u1", raw={})
                    )
                    conn.event_queue.put_nowait(
                        DelegationCreatedEvent(
                            delegation_id="del_tarkil",
                            item_type="delegation",
                            target="hermes",
                            raw={},
                        )
                    )

                    # Wait for Hermes prompt.submit
                    for _ in range(50):
                        if hermes.submitted_prompts:
                            break
                        await asyncio.sleep(0.02)
                    assert len(hermes.submitted_prompts) == 1
                    submitted = hermes.submitted_prompts[0]
                    vc = str(submitted.get("voice_context") or "")
                    assert "Speaker recognition estimate: Tarkil" in vc
                    assert "NOT authentication" in vc
                    assert "Approval" in vc
                    assert "Preferred member profile: butler" in vc

                    # Wait for delegation completion before Turn 2
                    for _ in range(40):
                        if conn.speakables:
                            break
                        await asyncio.sleep(0.02)

                    # Turn 2: Unknown Guest speaks -> Guest access blocks Hermes Delegation!
                    prior_prompt_count = len(hermes.submitted_prompts)
                    prior_speakable_count = len(conn.speakables)
                    await ws.send_bytes(guest_pcm_24k)
                    await asyncio.sleep(0.05)
                    conn.event_queue.put_nowait(
                        InputTranscriptEvent(text="Unlock the front door", start_ms=600, end_ms=1100, item_id="u2", raw={})
                    )
                    conn.event_queue.put_nowait(
                        DelegationCreatedEvent(
                            delegation_id="del_guest",
                            item_type="delegation",
                            target="hermes",
                            raw={},
                        )
                    )

                    # Wait for local Guest access speakable reply
                    for _ in range(50):
                        if len(conn.speakables) > prior_speakable_count:
                            break
                        await asyncio.sleep(0.02)

                    assert len(conn.speakables) > prior_speakable_count
                    guest_reply, guest_del_id = conn.speakables[-1]
                    assert guest_del_id == "del_guest"
                    assert "Guest mode" in guest_reply
                    # CRITICAL: Zero Hermes prompt.submit calls occurred for the unrecognized guest!
                    assert len(hermes.submitted_prompts) == prior_prompt_count
