"""Unit tests for the ``frameless_bidi`` wire codec."""

from __future__ import annotations

import pytest

from hermes_voice_bridge.errors import ProtocolViolationError
from hermes_voice_bridge.voice.frameless_bidi import (
    FRAMELESS_APPEND_MAX_BYTES,
    DelegationCreatedEvent,
    InputTranscriptEvent,
    OutputTranscriptEvent,
    SessionClosedEvent,
    SessionStartedEvent,
    WireErrorEvent,
    chunk_utf8,
    decode_wire_event,
    encode_commentary_append,
    encode_input_audio_pause,
    encode_input_audio_resume,
    encode_session_close,
    encode_speakable_append,
    parse_wire_protocol,
    serialize_wire_event,
)


def test_chunk_utf8_preserves_multibyte_boundaries() -> None:
    text = ("Hello café 你好世界 🎙️🔥 " * 40).strip()
    chunks = chunk_utf8(text, max_bytes=FRAMELESS_APPEND_MAX_BYTES)
    assert len(chunks) > 1
    assert "".join(chunks) == text
    for chunk in chunks:
        encoded = chunk.encode("utf-8")
        assert 0 < len(encoded) <= FRAMELESS_APPEND_MAX_BYTES
        assert encoded.decode("utf-8") == chunk


def test_chunk_utf8_exact_4_byte_emoji_boundaries() -> None:
    emojis = "🎙️" * 200  # Each glyph contains multi-byte code points.
    chunks = chunk_utf8(emojis, max_bytes=32)
    assert "".join(chunks) == emojis
    for chunk in chunks:
        assert len(chunk.encode("utf-8")) <= 32


@pytest.mark.parametrize("delegation_id", ["del_abc123", None])
def test_encode_speakable_append_strict_500_byte_frames(delegation_id: str | None) -> None:
    text = 'Lisbon is 21°C — "sunny" with light breeze.\n你好世界 🎙️🔥 ' * 25
    frames = encode_speakable_append(text, delegation_id=delegation_id)
    assert len(frames) >= 3

    reconstructed = []
    for frame in frames:
        wire = serialize_wire_event(frame).encode("utf-8")
        assert len(wire) <= FRAMELESS_APPEND_MAX_BYTES
        if delegation_id is not None:
            assert frame["type"] == "delegation.context.append"
            assert frame["delegation_item_id"] == delegation_id
        else:
            assert frame["type"] == "session.context.append"
            assert "delegation_item_id" not in frame
        assert frame["channel"] == "speakable"
        assert len(frame["content"]) == 1
        assert frame["content"][0]["type"] == "input_text"
        chunk = frame["content"][0]["text"]
        assert len(chunk.encode("utf-8")) <= FRAMELESS_APPEND_MAX_BYTES
        reconstructed.append(chunk)

    assert "".join(reconstructed) == text


@pytest.mark.parametrize("delegation_id", ["del_xyz789", None])
def test_encode_commentary_append_uses_commentary_channel(delegation_id: str | None) -> None:
    text = "Checking your calendar for tomorrow morning..."
    frames = encode_commentary_append(text, delegation_id=delegation_id)
    assert len(frames) == 1
    frame = frames[0]
    assert len(serialize_wire_event(frame).encode("utf-8")) <= FRAMELESS_APPEND_MAX_BYTES
    assert frame["channel"] == "commentary"
    assert frame["content"] == [{"type": "input_text", "text": text}]
    if delegation_id is not None:
        assert frame["type"] == "delegation.context.append"
        assert frame["delegation_item_id"] == delegation_id
    else:
        assert frame["type"] == "session.context.append"


def test_encode_empty_text_returns_no_frames() -> None:
    assert encode_speakable_append("", delegation_id="del_1") == []
    assert encode_commentary_append("", delegation_id=None) == []


def test_encode_control_frames() -> None:
    assert encode_input_audio_pause() == {"type": "input_audio.pause"}
    assert encode_input_audio_resume() == {"type": "input_audio.resume"}
    assert encode_session_close() == {"type": "session.close"}


def test_decode_all_supported_events() -> None:
    started = decode_wire_event('{"type":"session.started","session":{"id":"sess_1"}}')
    assert isinstance(started, SessionStartedEvent)
    assert started.session_id == "sess_1"

    inp = decode_wire_event(
        '{"type":"input_transcript.added","item":{"id":"i1","text":"Turn on kitchen lights"},'
        '"start_ms":100,"end_ms":900}'
    )
    assert isinstance(inp, InputTranscriptEvent)
    assert inp.text == "Turn on kitchen lights"
    assert inp.start_ms == 100
    assert inp.end_ms == 900
    assert inp.item_id == "i1"

    out = decode_wire_event(
        '{"type":"output_transcript.added","item":{"id":"o1","text":"Done."},'
        '"start_ms":1000,"end_ms":1300}'
    )
    assert isinstance(out, OutputTranscriptEvent)
    assert out.text == "Done."
    assert out.start_ms == 1000
    assert out.end_ms == 1300

    deleg = decode_wire_event(
        '{"type":"delegation.created","item":{"id":"del_99","type":"delegation","target":"client"}}'
    )
    assert isinstance(deleg, DelegationCreatedEvent)
    assert deleg.delegation_id == "del_99"
    assert deleg.item_type == "delegation"
    assert deleg.target == "client"

    err = decode_wire_event(
        '{"type":"error","error":{"code":"invalid_value","message":"bad field"}}'
    )
    assert isinstance(err, WireErrorEvent)
    assert err.code == "invalid_value"
    assert err.message == "bad field"

    closed = decode_wire_event('{"type":"session.closed","reason":"client_closed"}')
    assert isinstance(closed, SessionClosedEvent)
    assert closed.reason == "client_closed"


@pytest.mark.parametrize(
    "payload",
    [
        {"type": "delegation.created", "item": {"id": "del_1", "type": "delegation", "target": "server"}},
        {"type": "delegation.created", "item": {"id": "del_2", "type": "message", "target": "client"}},
        {"type": "delegation.created", "item": {"type": "delegation", "target": "client"}},
        {"type": "delegation.created", "item": {"id": "", "type": "delegation", "target": "client"}},
        {"type": "delegation.created"},
        {"type": "unknown.event", "foo": "bar"},
    ],
)
def test_decode_ignores_non_client_delegations_and_unknown_events(payload: dict) -> None:
    assert decode_wire_event(payload) is None


def test_decode_malformed_frame_raises_protocol_violation() -> None:
    with pytest.raises(ProtocolViolationError):
        decode_wire_event("{not-json")
    with pytest.raises(ProtocolViolationError):
        decode_wire_event("[1, 2, 3]")
    with pytest.raises(ProtocolViolationError):
        decode_wire_event('{"no_type": true}')


def test_parse_wire_protocol() -> None:
    assert parse_wire_protocol("frameless_bidi") == "frameless_bidi"
    assert parse_wire_protocol("live") == "live"
    assert parse_wire_protocol(None) == "live"
    assert parse_wire_protocol("") == "live"
    with pytest.raises(ProtocolViolationError):
        parse_wire_protocol("realtime_api_v1")


def test_encode_and_decode_openai_live_dialect() -> None:
    speak_frames = encode_speakable_append("Good evening, sir.", delegation_id="del_1", protocol="live")
    assert speak_frames == [
        {
            "type": "session.commentary.append",
            "delegation_id": "del_1",
            "content": "Good evening, sir.",
        }
    ]
    think_frames = encode_commentary_append("Checking cellar...", delegation_id=None, protocol="live")
    assert think_frames == [
        {
            "type": "session.thinking.append",
            "delegation_id": None,
            "content": "Checking cellar...",
        }
    ]
    assert encode_input_audio_pause(protocol="live") == {"type": "session.input_audio.mute"}
    assert encode_input_audio_resume(protocol="live") == {"type": "session.input_audio.unmute"}

    inp = decode_wire_event(
        '{"type":"session.input_transcript.delta","delta":"Where is the burgundy?","start_ms":10,"end_ms":420}'
    )
    assert isinstance(inp, InputTranscriptEvent)
    assert inp.text == "Where is the burgundy?"
    assert inp.start_ms == 10
    assert inp.end_ms == 420

    out = decode_wire_event(
        '{"type":"session.output_transcript.delta","delta":"Second shelf.","start_ms":500,"end_ms":900}'
    )
    assert isinstance(out, OutputTranscriptEvent)
    assert out.text == "Second shelf."

    deleg = decode_wire_event(
        '{"type":"session.delegation.created","delegation":{"id":"del_live_1","type":"delegation","target":"client"}}'
    )
    assert isinstance(deleg, DelegationCreatedEvent)
    assert deleg.delegation_id == "del_live_1"

    # OpenAI Live API may omit target/type on client delegation items.
    deleg_minimal = decode_wire_event(
        '{"type":"session.delegation.created","delegation":{"id":"del_live_2"}}'
    )
    assert isinstance(deleg_minimal, DelegationCreatedEvent)
    assert deleg_minimal.delegation_id == "del_live_2"
