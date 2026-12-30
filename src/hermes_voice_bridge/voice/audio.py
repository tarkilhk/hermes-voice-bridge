"""Bounded in-memory 24 kHz mono PCM16 audio primitives for aiortc WebRTC tracks.

Zero permanent audio recordings: all buffers stay bounded in memory and discard on
delivery, clear, or stop.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from fractions import Fraction

import av
import numpy as np
from aiortc import MediaStreamTrack
from aiortc.mediastreams import MediaStreamError

AUDIO_SAMPLE_RATE = 24000
AUDIO_CHANNELS = 1
AUDIO_SAMPLE_WIDTH = 2  # 16-bit signed little-endian PCM
MIN_SUPPORTED_SAMPLE_RATE = 8000
MAX_SUPPORTED_SAMPLE_RATE = 48000
FRAME_DURATION_MS = 20
SAMPLES_PER_FRAME = (AUDIO_SAMPLE_RATE * FRAME_DURATION_MS) // 1000  # 480
BYTES_PER_FRAME = SAMPLES_PER_FRAME * AUDIO_CHANNELS * AUDIO_SAMPLE_WIDTH  # 960
_FRAME_DURATION_S = FRAME_DURATION_MS / 1000.0
_TIME_BASE = Fraction(1, AUDIO_SAMPLE_RATE)
_SILENCE_FRAME = b"\x00" * BYTES_PER_FRAME


class QueuedPcmAudioTrack(MediaStreamTrack):
    """20 ms paced 24 kHz mono PCM16 outbound aiortc audio track.

    Maintains a strictly bounded in-memory ring of 20 ms frames and immediately discards
    all buffered audio on ``clear()`` or ``stop()``.
    """

    kind = "audio"

    def __init__(self, *, max_buffered_frames: int = 250) -> None:
        super().__init__()
        if max_buffered_frames <= 0:
            raise ValueError(f"max_buffered_frames must be positive, got {max_buffered_frames}")
        self._max_buffered_frames = max_buffered_frames
        self._frames: deque[bytes] = deque(maxlen=max_buffered_frames)
        self._remainder = bytearray()
        self._stopped = False
        self._start_time: float | None = None
        self._pts = 0
        self._dropped_frames = 0

    @property
    def buffered_frames(self) -> int:
        """Number of complete 20 ms frames currently queued in memory."""
        return len(self._frames)

    @property
    def buffered_bytes(self) -> int:
        """Total audio bytes currently held in memory."""
        return len(self._frames) * BYTES_PER_FRAME + len(self._remainder)

    @property
    def dropped_frames(self) -> int:
        """Count of oldest frames evicted because the bounded buffer reached capacity."""
        return self._dropped_frames

    def push_pcm(self, pcm_bytes: bytes, *, pad_tail: bool = False) -> int:
        """Enqueue 24 kHz mono PCM16 bytes into the bounded in-memory buffer.

        Returns the number of 20 ms frames enqueued.
        """
        if self._stopped or not pcm_bytes:
            return 0

        self._remainder.extend(pcm_bytes)
        enqueued = 0
        while len(self._remainder) >= BYTES_PER_FRAME:
            chunk = bytes(self._remainder[:BYTES_PER_FRAME])
            del self._remainder[:BYTES_PER_FRAME]
            if len(self._frames) == self._max_buffered_frames:
                self._dropped_frames += 1
            self._frames.append(chunk)
            enqueued += 1

        if pad_tail and self._remainder:
            padded = bytes(self._remainder) + b"\x00" * (BYTES_PER_FRAME - len(self._remainder))
            self._remainder.clear()
            if len(self._frames) == self._max_buffered_frames:
                self._dropped_frames += 1
            self._frames.append(padded)
            enqueued += 1

        return enqueued

    def clear(self) -> None:
        """Immediately discard all buffered audio in memory."""
        self._frames.clear()
        self._remainder.clear()

    def stop(self) -> None:
        """Stop the track and discard all in-memory audio buffers."""
        self._stopped = True
        self.clear()
        super().stop()

    async def recv(self) -> av.AudioFrame:
        """Emit the next 20 ms 24 kHz mono PCM16 ``av.AudioFrame`` paced to real time."""
        if self._stopped or self.readyState != "live":
            raise MediaStreamError("QueuedPcmAudioTrack is stopped")

        now = time.monotonic()
        if self._start_time is None:
            self._start_time = now
        else:
            target = self._start_time + (self._pts / AUDIO_SAMPLE_RATE)
            delay = target - now
            if delay > 0:
                await asyncio.sleep(delay)
            elif delay < -0.5:
                # Re-anchor clock after long scheduler pauses to avoid bursts.
                self._start_time = time.monotonic() - (self._pts / AUDIO_SAMPLE_RATE)

        if self._stopped or self.readyState != "live":
            raise MediaStreamError("QueuedPcmAudioTrack is stopped")

        pcm_frame = self._frames.popleft() if self._frames else _SILENCE_FRAME
        samples = np.frombuffer(pcm_frame, dtype="<i2").reshape(1, SAMPLES_PER_FRAME)
        frame = av.AudioFrame.from_ndarray(samples, format="s16", layout="mono")
        frame.sample_rate = AUDIO_SAMPLE_RATE
        frame.pts = self._pts
        frame.time_base = _TIME_BASE
        self._pts += SAMPLES_PER_FRAME
        return frame


class PcmOutputResampler:
    """Resamples arbitrary inbound ``av.AudioFrame`` instances to 24 kHz mono PCM16 bytes."""

    def __init__(self, *, sample_rate: int = AUDIO_SAMPLE_RATE) -> None:
        self._sample_rate = sample_rate
        self._resampler = av.AudioResampler(
            format="s16",
            layout="mono",
            rate=sample_rate,
        )

    def resample(self, frame: av.AudioFrame) -> bytes:
        """Convert an inbound ``av.AudioFrame`` to 24 kHz mono PCM16 little-endian bytes."""
        resampled_frames = self._resampler.resample(frame)
        if not resampled_frames:
            return b""
        chunks: list[bytes] = []
        for out_frame in resampled_frames:
            arr = np.asarray(out_frame.to_ndarray(), dtype="<i2")
            chunks.append(arr.tobytes())
        return b"".join(chunks)


class PcmStreamResampler:
    """Stateful mono PCM16 stream resampler (e.g. 16 kHz XMOS mic <-> 24 kHz <-> 48 kHz DAC).

    Zero-copy pass-through when ``in_rate == out_rate``. Keeps no permanent recordings and
    maintains only the minimal libswresample filter state + 1-byte odd-frame remainder.
    """

    def __init__(self, in_rate: int, out_rate: int) -> None:
        if not (MIN_SUPPORTED_SAMPLE_RATE <= in_rate <= MAX_SUPPORTED_SAMPLE_RATE):
            raise ValueError(
                f"in_rate must be between {MIN_SUPPORTED_SAMPLE_RATE} and "
                f"{MAX_SUPPORTED_SAMPLE_RATE}, got {in_rate}"
            )
        if not (MIN_SUPPORTED_SAMPLE_RATE <= out_rate <= MAX_SUPPORTED_SAMPLE_RATE):
            raise ValueError(
                f"out_rate must be between {MIN_SUPPORTED_SAMPLE_RATE} and "
                f"{MAX_SUPPORTED_SAMPLE_RATE}, got {out_rate}"
            )
        self._in_rate = int(in_rate)
        self._out_rate = int(out_rate)
        self._remainder = bytearray()
        self._pts = 0
        self._time_base = Fraction(1, self._in_rate)
        self._resampler: av.AudioResampler | None = (
            None
            if self._in_rate == self._out_rate
            else av.AudioResampler(format="s16", layout="mono", rate=self._out_rate)
        )

    @property
    def in_rate(self) -> int:
        return self._in_rate

    @property
    def out_rate(self) -> int:
        return self._out_rate

    def reset(self) -> None:
        """Reset filter state and discard any unaligned trailing byte."""
        self._remainder.clear()
        self._pts = 0
        if self._in_rate != self._out_rate:
            self._resampler = av.AudioResampler(format="s16", layout="mono", rate=self._out_rate)

    def resample(self, pcm_bytes: bytes) -> bytes:
        """Resample raw mono signed 16-bit little-endian PCM bytes."""
        if not pcm_bytes:
            return b""
        if self._resampler is None:
            return pcm_bytes

        if self._remainder:
            data = bytes(self._remainder) + pcm_bytes
            self._remainder.clear()
        else:
            data = pcm_bytes

        if len(data) % AUDIO_SAMPLE_WIDTH != 0:
            self._remainder.append(data[-1])
            data = data[:-1]
        if not data:
            return b""

        samples = np.frombuffer(data, dtype="<i2").reshape(1, -1)
        frame = av.AudioFrame.from_ndarray(samples, format="s16", layout="mono")
        frame.sample_rate = self._in_rate
        frame.pts = self._pts
        frame.time_base = self._time_base
        self._pts += samples.shape[1]

        out_frames = self._resampler.resample(frame)
        if not out_frames:
            return b""
        chunks: list[bytes] = []
        for out_frame in out_frames:
            arr = np.asarray(out_frame.to_ndarray(), dtype="<i2")
            chunks.append(arr.tobytes())
        return b"".join(chunks)


def generate_pcm16_tone(
    duration_ms: int,
    *,
    frequency_hz: float = 440.0,
    amplitude: float = 0.25,
    sample_rate: int = AUDIO_SAMPLE_RATE,
) -> bytes:
    """Generate a synthetic 24 kHz mono PCM16 sine wave clip in memory."""
    if duration_ms <= 0:
        raise ValueError(f"duration_ms must be positive, got {duration_ms}")
    if not (0.0 < amplitude <= 1.0):
        raise ValueError(f"amplitude must be in (0, 1], got {amplitude}")

    total_samples = (sample_rate * duration_ms) // 1000
    peak = int(32767 * amplitude)
    indices = np.arange(total_samples, dtype=np.float64)
    wave = np.sin(2.0 * math.pi * frequency_hz * indices / sample_rate)
    samples = np.clip(np.round(wave * peak), -32768, 32767).astype("<i2")
    return samples.tobytes()
