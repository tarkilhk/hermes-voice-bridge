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
        # auth: auto (allows fallback to paid API/Nous) -> MUST fail closed
        {
            "engines": {
                "gpt-live": {
                    "available": True,
                    "auth": "auto",
                    "source": "ChatGPT subscription",
                }
            }
        },
        # auth: api_key -> MUST fail closed
        {
            "engines": {
                "gpt-live": {
                    "available": True,
                    "auth": "api_key",
                    "source": "OpenAI API key",
                }
            }
        },
        # auth: nous -> MUST fail closed
        {
            "engines": {
                "gpt-live": {
                    "available": True,
                    "auth": "nous",
                    "source": "Nous credits",
                }
            }
        },
        # wrong source even when auth == subscription -> MUST fail closed
        {
            "engines": {
                "gpt-live": {
                    "available": True,
                    "auth": "subscription",
                    "source": "OpenAI API key",
                }
            }
        },
        # available == False -> MUST fail closed
        {
            "engines": {
                "gpt-live": {
                    "available": False,
                    "auth": "subscription",
                    "source": "ChatGPT subscription",
                }
            }
        },
        # missing gpt-live engine -> MUST fail closed
        {"engines": {}},
    ],
)
async def test_preflight_fails_closed_on_non_subscription_status(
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


async def test_rejects_auth_fallback_before_set_remote_description() -> None:
    async with FakeHermesServer(token="tok") as server:
        server.session_response_override = {
            "ok": True,
            "session": {"id": "sess_bad"},
            "transport": {"type": "webrtc", "sdp": "v=0\r\n"},
            "protocol": "frameless_bidi",
            "engine": "gpt-live",
            "auth_fallback": {"from": "subscription", "to": "api_key"},
        }
        cfg = BridgeConfig(hermes_base_url=server.base_url, hermes_session_token="tok")
        async with HermesClient(cfg) as hermes:
            engine = GptLiveEngine(hermes, cfg)
            with patch.object(
                RTCPeerConnection,
                "setRemoteDescription",
                new_callable=AsyncMock,
            ) as mock_set_remote:
                with pytest.raises(SubscriptionAuthError):
                    await engine.connect()
                mock_set_remote.assert_not_called()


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
