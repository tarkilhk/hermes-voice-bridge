"""Protocol-seam tests for GptLiveEngine fail-closed auth, persona injection, and WebRTC round-trip."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from aiortc import RTCPeerConnection

from hermes_voice_bridge.config import BridgeConfig
from hermes_voice_bridge.errors import ProtocolViolationError, SubscriptionAuthError
from hermes_voice_bridge.hermes.client import HermesClient
from hermes_voice_bridge.voice.audio import generate_pcm16_tone
from hermes_voice_bridge.voice.engine import GptLiveEngine, VoiceSessionContext
from hermes_voice_bridge.voice.frameless_bidi import (
    FRAMELESS_APPEND_MAX_BYTES,
    DelegationCreatedEvent,
    InputTranscriptEvent,
    OutputTranscriptEvent,
    SessionStartedEvent,
)
from tests.harness.fake_hermes import FakeHermesServer


@pytest.mark.parametrize(
    "status_payload",
    [
        # available == False -> MUST fail
        {
            "engines": {
                "gpt-live": {
                    "available": False,
                    "auth": "subscription",
                    "source": "ChatGPT subscription",
                    "reason": "Sign in with ChatGPT or add an OpenAI API key",
                }
            }
        },
        # missing gpt-live engine -> MUST fail
        {"engines": {}},
    ],
)
async def test_preflight_fails_when_gpt_live_unavailable(
    status_payload: dict,
) -> None:
    async with FakeHermesServer(token="tok") as server:
        server.voice_live_status = status_payload
        cfg = BridgeConfig(hermes_base_url=server.base_url, hermes_session_token="tok")
        async with HermesClient(cfg) as hermes:
            engine = GptLiveEngine(hermes, cfg)
            with pytest.raises(SubscriptionAuthError):
                await engine.connect()
            # Never negotiated SDP when preflight failed.
            assert server.session_requests == []


@pytest.mark.parametrize(
    "status_payload",
    [
        {
            "engines": {
                "gpt-live": {
                    "available": True,
                    "auth": "api_key",
                    "source": "OpenAI API key",
                    "model": "gpt-live-1.2",
                    "voice": "cedar",
                }
            }
        },
        {
            "engines": {
                "gpt-live": {
                    "available": True,
                    "auth": "auto",
                    "source": "ChatGPT subscription",
                    "model": "gpt-live-1.1-codex",
                    "voice": "",
                }
            }
        },
        {
            "engines": {
                "gpt-live": {
                    "available": True,
                    "auth": "nous",
                    "source": "Nous subscription",
                    "model": "gpt-live-1.2",
                    "voice": "cedar",
                }
            }
        },
        {
            "engines": {
                "gpt-live": {
                    "available": True,
                    "auth": "subscription",
                    "source": "ChatGPT subscription",
                    "model": "gpt-live-1.1-codex",
                    "voice": "arbor",
                }
            }
        },
    ],
)
async def test_preflight_accepts_any_available_hermes_auth_mode(
    status_payload: dict,
) -> None:
    async with FakeHermesServer(token="tok") as server:
        server.voice_live_status = status_payload
        cfg = BridgeConfig(hermes_base_url=server.base_url, hermes_session_token="tok")
        async with HermesClient(cfg) as hermes:
            engine = GptLiveEngine(hermes, cfg)
            status = await engine.check_preflight()
            assert status.engines["gpt-live"].available is True


async def test_accepts_auth_fallback_and_releases_nous_session_on_close() -> None:
    async with FakeHermesServer(token="tok", auto_trigger_delegation=False) as server:
        server.voice_live_status = {
            "engines": {
                "gpt-live": {
                    "available": True,
                    "auth": "auto",
                    "source": "Nous subscription",
                    "model": "gpt-live-1.2",
                    "voice": "cedar",
                }
            }
        }
        server.session_protocol = None  # OpenAI Live API / Nous omits protocol
        server.session_extra_fields = {
            "auth_fallback": {"from": "subscription", "to": "nous"},
            "release_id": "rel_nous_123",
        }
        cfg = BridgeConfig(
            hermes_base_url=server.base_url,
            hermes_session_token="tok",
            hermes_profile="alfred",
        )
        async with HermesClient(cfg) as hermes:
            engine = GptLiveEngine(hermes, cfg)
            conn = await engine.connect()
            assert conn.is_connected
            assert conn.protocol == "live"
            await conn.close()
        assert server.release_requests == [
            {
                "profile": "alfred",
                "body": {"engine": "gpt-live", "release_id": "rel_nous_123"},
            }
        ]


async def test_real_aiortc_loopback_openai_live_api_key_roundtrip() -> None:
    """End-to-end WebRTC + oai-events round-trip using OpenAI API key ``live`` dialect."""
    async with FakeHermesServer(
        token="tok",
        transcript_fragments=["Where is the", "Vin de Constance?"],
    ) as server:
        server.voice_live_status = {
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
        server.session_protocol = None  # Hermes _api_session returns OpenAI JSON with no protocol field.
        cfg = BridgeConfig(hermes_base_url=server.base_url, hermes_session_token="tok")
        async with HermesClient(cfg) as hermes:
            engine = GptLiveEngine(hermes, cfg)
            conn = await engine.connect(
                VoiceSessionContext(room_name="Living Room", device_id="voice-pe-living-room")
            )
            try:
                assert conn.is_connected
                assert conn.protocol == "live"
                assert server.session_requests[0].raw_body["engine"] == "gpt-live"

                clip = generate_pcm16_tone(duration_ms=400, frequency_hz=440.0, amplitude=0.35)
                assert conn.push_input_audio(clip, pad_tail=True) > 0

                transcripts: list[str] = []
                delegation_id: str | None = None
                while delegation_id is None:
                    ev = await conn.next_event(timeout_s=10.0)
                    if isinstance(ev, InputTranscriptEvent):
                        transcripts.append(ev.text)
                    elif isinstance(ev, DelegationCreatedEvent):
                        delegation_id = ev.delegation_id

                assert transcripts == ["Where is the", "Vin de Constance?"]
                assert delegation_id is not None

                conn.pause_input_audio()
                conn.resume_input_audio()
                conn.send_commentary("Checking the wine fridge...", delegation_id=delegation_id)
                reply = "It is on the bottom rack of the EuroCave, sir."
                sent_frames = conn.send_speakable(reply, delegation_id=delegation_id)
                assert sent_frames == [
                    {
                        "type": "session.commentary.append",
                        "delegation_id": delegation_id,
                        "content": reply,
                    }
                ]

                ev = await conn.next_event(timeout_s=10.0)
                assert isinstance(ev, OutputTranscriptEvent)
                assert ev.text == reply

                received_audio = b""
                for _ in range(3):
                    received_audio += await conn.next_output_audio(timeout_s=10.0)
                assert len(received_audio) > 0
            finally:
                await conn.close()

            assert server.last_peer is not None
            assert server.last_peer.pause_count == 1
            assert server.last_peer.resume_count == 1
            assert server.last_peer.session_close_received is True


async def test_rejects_wrong_protocol_before_set_remote_description() -> None:
    async with FakeHermesServer(token="tok") as server:
        server.session_response_override = {
            "ok": True,
            "session": {"id": "sess_wrong_proto"},
            "transport": {"type": "webrtc", "sdp": "v=0\r\n"},
            "protocol": "realtime_api_v1",
            "engine": "gpt-live",
        }
        cfg = BridgeConfig(hermes_base_url=server.base_url, hermes_session_token="tok")
        async with HermesClient(cfg) as hermes:
            engine = GptLiveEngine(hermes, cfg)
            with patch.object(
                RTCPeerConnection,
                "setRemoteDescription",
                new_callable=AsyncMock,
            ) as mock_set_remote:
                with pytest.raises(ProtocolViolationError):
                    await engine.connect()
                mock_set_remote.assert_not_called()


async def test_developer_persona_injection_enabled_and_disabled() -> None:
    async with FakeHermesServer(token="tok", auto_trigger_delegation=False) as server:
        # 1. Enabled (default): prepends developer item with Hermes persona + room/device.
        cfg_on = BridgeConfig(
            hermes_base_url=server.base_url,
            hermes_session_token="tok",
            inject_developer_persona=True,
        )
        async with HermesClient(cfg_on) as hermes:
            engine = GptLiveEngine(hermes, cfg_on)
            conn = await engine.connect(
                VoiceSessionContext(
                    room_name="Kitchen",
                    device_id="kitchen-speaker-1",
                    history=[{"type": "message", "role": "user", "content": []}],
                )
            )
            await conn.close()

        req_on = server.session_requests[0]
        assert req_on.history is not None
        assert len(req_on.history) == 2
        dev_item = req_on.history[0]
        assert dev_item["type"] == "message"
        assert dev_item["role"] == "developer"
        persona_text = dev_item["content"][0]["text"]
        assert "Hermes" in persona_text
        assert "Kitchen" in persona_text
        assert "kitchen-speaker-1" in persona_text

        # 2. Disabled: omits developer item, passes only caller history.
        cfg_off = BridgeConfig(
            hermes_base_url=server.base_url,
            hermes_session_token="tok",
            inject_developer_persona=False,
        )
        async with HermesClient(cfg_off) as hermes:
            engine = GptLiveEngine(hermes, cfg_off)
            conn = await engine.connect(
                VoiceSessionContext(room_name="Office", device_id="office-1")
            )
            await conn.close()

        req_off = server.session_requests[1]
        assert req_off.history == []


async def test_real_aiortc_loopback_sdp_datachannel_and_audio_roundtrip() -> None:
    async with FakeHermesServer(
        token="tok",
        transcript_fragments=["Check the oven", "timer please"],
    ) as server:
        cfg = BridgeConfig(hermes_base_url=server.base_url, hermes_session_token="tok")
        async with HermesClient(cfg) as hermes:
            engine = GptLiveEngine(hermes, cfg)
            conn = await engine.connect(
                VoiceSessionContext(room_name="Kitchen", device_id="kitchen-dev")
            )
            try:
                assert conn.is_connected
                assert conn.protocol == "frameless_bidi"
                # SDP offer preserved byte-exact including trailing CRLF.
                assert server.session_requests[0].sdp.endswith("\r\n")

                # Push real synthetic 24 kHz PCM16 audio clip over WebRTC outbound track.
                clip = generate_pcm16_tone(duration_ms=400, frequency_hz=440.0, amplitude=0.35)
                assert conn.push_input_audio(clip, pad_tail=True) > 0

                # Collect session.started, input_transcript.added, and delegation.created.
                saw_started = False
                transcripts: list[str] = []
                delegation_id: str | None = None
                while delegation_id is None:
                    ev = await conn.next_event(timeout_s=10.0)
                    if isinstance(ev, SessionStartedEvent):
                        saw_started = True
                    elif isinstance(ev, InputTranscriptEvent):
                        transcripts.append(ev.text)
                    elif isinstance(ev, DelegationCreatedEvent):
                        delegation_id = ev.delegation_id

                assert saw_started
                assert transcripts == ["Check the oven", "timer please"]
                assert delegation_id is not None

                # Send pause/resume, commentary, and multi-chunk UTF-8 speakable reply.
                conn.pause_input_audio()
                conn.resume_input_audio()
                conn.send_commentary("Checking timer status...", delegation_id=delegation_id)
                long_reply = "Your oven timer has 8 minutes remaining — 你好 🎙️ " * 14
                sent_frames = conn.send_speakable(long_reply, delegation_id=delegation_id)
                assert len(sent_frames) >= 2

                # Receive output_transcript.added and real resampled 24 kHz PCM16 output audio.
                received_transcripts: list[str] = []
                received_audio_bytes = 0
                for _ in range(len(sent_frames)):
                    ev = await conn.next_event(timeout_s=10.0)
                    assert isinstance(ev, OutputTranscriptEvent)
                    received_transcripts.append(ev.text)

                for _ in range(3):
                    pcm = await conn.next_output_audio(timeout_s=10.0)
                    received_audio_bytes += len(pcm)

                assert "".join(received_transcripts) == long_reply
                assert received_audio_bytes > 0
            finally:
                await conn.close()

            # Verify zero audio retained after close.
            assert conn.outbound_track.buffered_bytes == 0
            assert conn.buffered_output_audio_frames == 0

            # Verify peer received real audio, <= 500-byte append frames, pause/resume, and session.close.
            peer = server.last_peer
            assert peer is not None
            assert peer.inbound_non_silent_frames > 0
            assert peer.pause_count == 1
            assert peer.resume_count == 1
            assert peer.session_close_received is True
            append_raw = [
                raw
                for raw in peer.received_raw_frames
                if "context.append" in raw
            ]
            assert len(append_raw) == len(sent_frames) + 1
            for raw in append_raw:
                assert len(raw.encode("utf-8")) <= FRAMELESS_APPEND_MAX_BYTES
