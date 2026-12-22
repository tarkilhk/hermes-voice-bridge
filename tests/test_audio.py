"""Unit tests for bounded in-memory 24 kHz PCM16 audio tracks and resampling."""

from __future__ import annotations

import av
import numpy as np
import pytest
from aiortc.mediastreams import MediaStreamError

from hermes_voice_bridge.voice.audio import (
    AUDIO_SAMPLE_RATE,
    BYTES_PER_FRAME,
    SAMPLES_PER_FRAME,
    PcmOutputResampler,
    QueuedPcmAudioTrack,
    generate_pcm16_tone,
)


async def test_queued_pcm_track_bounded_ring_and_discard_on_stop() -> None:
    track = QueuedPcmAudioTrack(max_buffered_frames=3)
    # Push 5 distinct frames -> only newest 3 kept, 2 dropped.
    payload = b"".join(bytes([i + 1]) * BYTES_PER_FRAME for i in range(5))
    enqueued = track.push_pcm(payload)
    assert enqueued == 5
    assert track.buffered_frames == 3
    assert track.dropped_frames == 2

    frame = await track.recv()
    assert frame.sample_rate == AUDIO_SAMPLE_RATE
    assert frame.samples == SAMPLES_PER_FRAME
    assert frame.layout.name == "mono"
    assert frame.format.name == "s16"
    # Oldest 2 frames (0x01, 0x02) were evicted, so first emitted frame is 0x03.
    raw = np.asarray(frame.to_ndarray(), dtype="<i2").tobytes()
    assert raw == bytes([3]) * BYTES_PER_FRAME

    # stop() immediately discards all remaining buffered audio in memory.
    track.stop()
    assert track.buffered_frames == 0
    assert track.buffered_bytes == 0
    assert track.push_pcm(bytes([9]) * BYTES_PER_FRAME) == 0
    with pytest.raises(MediaStreamError):
        await track.recv()


async def test_queued_pcm_track_emits_silence_when_empty() -> None:
    track = QueuedPcmAudioTrack(max_buffered_frames=4)
    try:
        frame = await track.recv()
        raw = np.asarray(frame.to_ndarray(), dtype="<i2").tobytes()
        assert raw == b"\x00" * BYTES_PER_FRAME
    finally:
        track.stop()


def test_resampler_converts_48khz_stereo_to_24khz_mono_pcm16() -> None:
    resampler = PcmOutputResampler()
    # 20 ms at 48 kHz stereo = 960 samples per channel.
    stereo_samples = np.full((1, 960 * 2), 4000, dtype="<i2")
    frame = av.AudioFrame.from_ndarray(stereo_samples, format="s16", layout="stereo")
    frame.sample_rate = 48000
    pcm_out = resampler.resample(frame)
    assert len(pcm_out) > 0
    assert len(pcm_out) % 2 == 0
    out_samples = np.frombuffer(pcm_out, dtype="<i2")
    assert np.max(np.abs(out_samples)) > 1000


def test_generate_pcm16_tone_produces_non_silent_24khz_bytes() -> None:
    clip = generate_pcm16_tone(duration_ms=100, frequency_hz=440.0, amplitude=0.3)
    expected_bytes = (AUDIO_SAMPLE_RATE * 100 // 1000) * 2
    assert len(clip) == expected_bytes
    samples = np.frombuffer(clip, dtype="<i2")
    assert int(np.max(np.abs(samples))) > 5000
