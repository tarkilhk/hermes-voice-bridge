"""Deterministic unit tests for UtteranceAccumulator and PreConnectAudioBuffer."""

from __future__ import annotations

import pytest

from hermes_voice_bridge.coordinator.session import PreConnectAudioBuffer
from hermes_voice_bridge.coordinator.utterance import (
    SettledAside,
    SettledDelegation,
    UtteranceAccumulator,
)
from hermes_voice_bridge.voice.frameless_bidi import (
    InputTranscriptEvent,
    OutputTranscriptEvent,
)


class FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, delta_s: float) -> float:
        self.now += delta_s
        return self.now


def test_utterance_tracks_fragments_timestamps_and_ids() -> None:
    clock = FakeClock(10.0)
    acc = UtteranceAccumulator(delegation_settle_s=1.5, clock=clock)

    f1 = acc.add_input_fragment(
        InputTranscriptEvent(
            text="What is the weather",
            start_ms=100,
            end_ms=420,
            item_id="in_1",
            raw={},
        )
    )
    f2 = acc.add_input_fragment(
        InputTranscriptEvent(
            text="in Lisbon?",
            start_ms=440,
            end_ms=800,
            item_id="in_2",
            raw={},
        )
    )
    a1 = acc.add_output_fragment(
        OutputTranscriptEvent(
            text="Let me check.",
            start_ms=900,
            end_ms=1300,
            item_id="out_1",
            raw={},
        )
    )

    assert f1 is not None and f2 is not None and a1 is not None
    assert f1.utterance_id == f2.utterance_id
    assert f1.start_ms == 100 and f1.end_ms == 420
    assert f2.start_ms == 440 and f2.end_ms == 800
    assert a1.speaker == "assistant"
    assert a1.utterance_id != f1.utterance_id
    assert acc.add_input_fragment("   ") is None
    assert acc.add_output_fragment("") is None


def test_delegation_hold_absorbs_mid_sentence_pause() -> None:
    clock = FakeClock(0.0)
    acc = UtteranceAccumulator(
        delegation_settle_s=1.5,
        delegation_hold_max_s=5.0,
        clock=clock,
    )

    acc.add_input_fragment("Check the oven timer", start_ms=0, end_ms=500)
    acc.on_delegation_created("del_1")

    # After 1.0s (< 1.5s settle), delegation MUST still be held.
    clock.advance(1.0)
    assert acc.poll_due() is None
    assert acc.has_pending_delegation is True
    assert acc.time_until_next_deadline() == pytest.approx(0.5)

    # User finishes sentence after mid-sentence pause -> extends settle timer.
    acc.add_input_fragment("and add five minutes", start_ms=1500, end_ms=2100)
    clock.advance(1.0)
    assert acc.poll_due() is None

    # After full 1.5s quiet since last fragment -> settles as ONE combined prompt.
    clock.advance(0.5)
    settled = acc.poll_due(room_header="Room: kitchen | Device: kitchen-1")
    assert isinstance(settled, SettledDelegation)
    assert settled.delegation_id == "del_1"
    assert settled.prompt == "Check the oven timer and add five minutes"
    assert "Room: kitchen | Device: kitchen-1" in settled.voice_context
    assert "User: Check the oven timer and add five minutes" in settled.voice_context
    assert len(settled.fragments) == 2
    assert settled.held_s == pytest.approx(2.5)
    assert acc.active_delegation_id == "del_1"


def test_delegation_hold_strictly_bounded_by_hold_max_s() -> None:
    clock = FakeClock(0.0)
    acc = UtteranceAccumulator(
        delegation_settle_s=1.5,
        delegation_hold_max_s=3.0,
        clock=clock,
    )

    acc.add_input_fragment("Part one")
    acc.on_delegation_created("del_cap")

    # Keep trickling fragments every 1.0s — hold must not exceed delegation_hold_max_s (3.0s).
    clock.advance(1.0)
    acc.add_input_fragment("part two")
    assert acc.poll_due() is None

    clock.advance(1.0)
    acc.add_input_fragment("part three")
    assert acc.poll_due() is None

    clock.advance(1.0)
    # Now at t=3.0s == delegation_hold_max_s; must settle immediately even though last fragment was 1.0s ago.
    settled = acc.poll_due()
    assert isinstance(settled, SettledDelegation)
    assert settled.prompt == "Part one part two part three"
    assert settled.held_s == pytest.approx(3.0)


def test_mid_delegation_aside_captured_when_no_new_delegation_emitted() -> None:
    clock = FakeClock(0.0)
    acc = UtteranceAccumulator(
        delegation_settle_s=1.0,
        delegation_hold_max_s=4.0,
        aside_settle_s=0.8,
        clock=clock,
    )

    acc.add_input_fragment("What is the weather in Lisbon?")
    acc.on_delegation_created("del_weather")
    clock.advance(1.0)
    settled = acc.poll_due()
    assert isinstance(settled, SettledDelegation)
    assert acc.active_delegation_id == "del_weather"

    # While Hermes is working on del_weather, user speaks a correction with no delegation.created.
    clock.advance(0.5)
    acc.add_input_fragment("actually make that")
    clock.advance(0.4)
    acc.add_input_fragment("in Celsius")
    assert acc.has_pending_aside is True
    assert acc.poll_due() is None

    clock.advance(0.8)
    aside = acc.poll_due()
    assert isinstance(aside, SettledAside)
    assert aside.active_delegation_id == "del_weather"
    assert aside.text == "actually make that in Celsius"
    assert aside.utterance_id != settled.utterance_id
    assert len(aside.fragments) == 2

    # If a new delegation.created arrives before aside settles, it supersedes aside cleanly.
    acc.add_input_fragment("also check Porto")
    acc.on_delegation_created("del_porto")
    assert acc.has_pending_aside is False
    assert acc.has_pending_delegation is True
    clock.advance(1.0)
    next_del = acc.poll_due()
    assert isinstance(next_del, SettledDelegation)
    assert next_del.delegation_id == "del_porto"
    assert next_del.prompt == "also check Porto"


def test_voice_context_window_strictly_bounded() -> None:
    clock = FakeClock(0.0)
    acc = UtteranceAccumulator(voice_context_max_chars=90, clock=clock)

    for idx in range(10):
        acc.add_input_fragment(f"Old user message number {idx}")
        acc.add_output_fragment(f"Old assistant reply number {idx}")

    ctx = acc.build_voice_context(room_header="Room: office")
    assert len(ctx) <= 90
    assert ctx.startswith("Room: office")
    assert "number 9" in ctx
    assert "number 0" not in ctx


def test_preconnect_audio_buffer_fifo_bounded_and_cleared_on_drain_and_clear() -> None:
    # 10 bytes max (even PCM16 sample boundary)
    buf = PreConnectAudioBuffer(max_bytes=10)
    assert buf.max_bytes == 10
    assert buf.is_empty

    buf.push(b"\x01\x00\x02\x00")  # 4 bytes
    buf.push(b"\x03\x00\x04\x00")  # 4 bytes -> total 8
    assert buf.buffered_bytes == 8
    assert buf.dropped_bytes == 0

    # Push 4 more bytes -> total 12 -> evicts oldest 2 bytes (PCM16 aligned)
    buf.push(b"\x05\x00\x06\x00")
    assert buf.buffered_bytes == 10
    assert buf.dropped_bytes == 2

    chunks = buf.drain()
    assert b"".join(chunks) == b"\x02\x00\x03\x00\x04\x00\x05\x00\x06\x00"
    # Immediately cleared on delivery
    assert buf.buffered_bytes == 0
    assert buf.is_empty
    assert buf.drain() == []

    # Clear discards immediately
    buf.push(b"\xaa\xbb\xcc\xdd")
    assert buf.buffered_bytes == 4
    buf.clear()
    assert buf.buffered_bytes == 0
    assert buf.is_empty


def test_preconnect_audio_buffer_default_10s_capacity() -> None:
    buf = PreConnectAudioBuffer()
    # 10s @ 24kHz mono s16le PCM16 = 480,000 bytes
    assert buf.max_bytes == 480_000
