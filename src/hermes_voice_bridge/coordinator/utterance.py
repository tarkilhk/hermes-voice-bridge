"""Utterance accumulation, delegation settle hold, and mid-delegation aside capture.

GPT-Live ``frameless_bidi`` emits neither VAD speech-end events nor prompt text inside
``delegation.created``. This module tracks timestamped user and assistant transcript
fragments within a bounded context window, holds newly created delegations briefly while
user speech is still arriving so mid-sentence pauses do not split requests, and captures
settled mid-delegation user utterances without a new ``delegation.created`` as ``aside``
corrections.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from hermes_voice_bridge.config import DEFAULT_VOICE_CONTEXT_MAX_CHARS
from hermes_voice_bridge.voice.frameless_bidi import InputTranscriptEvent, OutputTranscriptEvent

DEFAULT_DELEGATION_SETTLE_S = 1.5
DEFAULT_DELEGATION_HOLD_MAX_S = 5.0

Speaker = Literal["user", "assistant"]


@dataclass(frozen=True, slots=True)
class TranscriptFragment:
    """Single user or assistant transcript fragment with timing and utterance identity."""

    utterance_id: str
    speaker: Speaker
    text: str
    start_ms: int | None = None
    end_ms: int | None = None
    item_id: str | None = None
    received_at: float = 0.0


@dataclass(frozen=True, slots=True)
class SettledDelegation:
    """A delegation ready to submit to the Hermes Agent with assembled prompt & context."""

    delegation_id: str
    utterance_id: str
    prompt: str
    voice_context: str
    fragments: tuple[TranscriptFragment, ...]
    held_s: float


@dataclass(frozen=True, slots=True)
class SettledAside:
    """Mid-delegation user speech settled without a new ``delegation.created`` trigger."""

    utterance_id: str
    text: str
    active_delegation_id: str
    fragments: tuple[TranscriptFragment, ...]


@dataclass(slots=True)
class _PendingDelegation:
    delegation_id: str
    utterance_id: str
    created_at: float
    settle_deadline: float
    max_deadline: float


_NO_LEADING_SPACE_CHARS = frozenset(",.!?;:)]}'’”")


def _join_text_parts(parts: list[str]) -> str:
    """Join word/token transcript fragments cleanly without spurious spaces before punctuation."""
    out: list[str] = []
    for raw in parts:
        piece = raw.strip()
        if not piece:
            continue
        if not out:
            out.append(piece)
        elif piece[0] in _NO_LEADING_SPACE_CHARS:
            out.append(piece)
        else:
            out.append(" " + piece)
    return "".join(out)


def _join_fragments(fragments: list[TranscriptFragment]) -> str:
    return _join_text_parts([frag.text for frag in fragments])


class UtteranceAccumulator:
    """Accumulates transcript fragments, holds delegations across mid-sentence pauses,
    and captures mid-delegation aside utterances.
    """

    def __init__(
        self,
        *,
        voice_context_max_chars: int = DEFAULT_VOICE_CONTEXT_MAX_CHARS,
        delegation_settle_s: float = DEFAULT_DELEGATION_SETTLE_S,
        delegation_hold_max_s: float = DEFAULT_DELEGATION_HOLD_MAX_S,
        aside_settle_s: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if voice_context_max_chars <= 0:
            raise ValueError(
                f"voice_context_max_chars must be positive, got {voice_context_max_chars}"
            )
        if delegation_settle_s < 0:
            raise ValueError(
                f"delegation_settle_s must be non-negative, got {delegation_settle_s}"
            )
        if delegation_hold_max_s < delegation_settle_s:
            raise ValueError(
                f"delegation_hold_max_s ({delegation_hold_max_s}) must be >= "
                f"delegation_settle_s ({delegation_settle_s})"
            )
        effective_aside_settle = delegation_settle_s if aside_settle_s is None else aside_settle_s
        if effective_aside_settle < 0:
            raise ValueError(f"aside_settle_s must be non-negative, got {effective_aside_settle}")

        self._voice_context_max_chars = voice_context_max_chars
        self._delegation_settle_s = delegation_settle_s
        self._delegation_hold_max_s = delegation_hold_max_s
        self._aside_settle_s = effective_aside_settle
        self._clock = clock

        self._history: deque[TranscriptFragment] = deque()
        self._history_chars = 0

        self._next_user_utt_num = 1
        self._next_assistant_utt_num = 1
        self._current_user_utterance_id = self._allocate_utterance_id("user")
        self._current_assistant_utterance_id = self._allocate_utterance_id("assistant")

        self._pending_user_fragments: list[TranscriptFragment] = []
        self._pending_delegation: _PendingDelegation | None = None
        self._active_delegation_id: str | None = None
        self._aside_deadline: float | None = None

    @property
    def voice_context_max_chars(self) -> int:
        return self._voice_context_max_chars

    @property
    def delegation_settle_s(self) -> float:
        return self._delegation_settle_s

    @property
    def delegation_hold_max_s(self) -> float:
        return self._delegation_hold_max_s

    @property
    def active_delegation_id(self) -> str | None:
        return self._active_delegation_id

    @property
    def has_pending_delegation(self) -> bool:
        return self._pending_delegation is not None

    @property
    def has_pending_aside(self) -> bool:
        return (
            self._pending_delegation is None
            and self._active_delegation_id is not None
            and self._aside_deadline is not None
            and bool(self._pending_user_fragments)
        )

    @property
    def history(self) -> tuple[TranscriptFragment, ...]:
        return tuple(self._history)

    @property
    def pending_user_text(self) -> str:
        return _join_fragments(self._pending_user_fragments)

    def _allocate_utterance_id(self, speaker: Speaker) -> str:
        if speaker == "user":
            uid = f"u_{self._next_user_utt_num}"
            self._next_user_utt_num += 1
            return uid
        uid = f"a_{self._next_assistant_utt_num}"
        self._next_assistant_utt_num += 1
        return uid

    def _append_history(self, fragment: TranscriptFragment) -> None:
        entry_len = len(fragment.text) + 12  # account for speaker label & newline
        self._history.append(fragment)
        self._history_chars += entry_len
        # Retain a small headroom above voice_context_max_chars while keeping memory bounded.
        max_retained = max(self._voice_context_max_chars * 2, 256)
        while len(self._history) > 1 and self._history_chars > max_retained:
            dropped = self._history.popleft()
            self._history_chars -= len(dropped.text) + 12

    def add_input_fragment(
        self,
        event: InputTranscriptEvent | str,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        item_id: str | None = None,
    ) -> TranscriptFragment | None:
        """Record an inbound user speech transcript fragment."""
        if isinstance(event, InputTranscriptEvent):
            text = event.text
            start_ms = event.start_ms
            end_ms = event.end_ms
            item_id = event.item_id
        else:
            text = event

        cleaned = text.strip()
        if not cleaned:
            return None

        now = self._clock()
        fragment = TranscriptFragment(
            utterance_id=self._current_user_utterance_id,
            speaker="user",
            text=cleaned,
            start_ms=start_ms,
            end_ms=end_ms,
            item_id=item_id,
            received_at=now,
        )
        self._append_history(fragment)
        self._pending_user_fragments.append(fragment)

        if self._pending_delegation is not None:
            # Extend settle timer while user continues speaking, capped at max_deadline.
            extended = now + self._delegation_settle_s
            self._pending_delegation.settle_deadline = min(
                extended, self._pending_delegation.max_deadline
            )
        elif self._active_delegation_id is not None:
            # User spoke during an active delegation without a new delegation.created.
            self._aside_deadline = now + self._aside_settle_s

        return fragment

    def add_output_fragment(
        self,
        event: OutputTranscriptEvent | str,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        item_id: str | None = None,
    ) -> TranscriptFragment | None:
        """Record an outbound assistant speech transcript fragment."""
        if isinstance(event, OutputTranscriptEvent):
            text = event.text
            start_ms = event.start_ms
            end_ms = event.end_ms
            item_id = event.item_id
        else:
            text = event

        cleaned = text.strip()
        if not cleaned:
            return None

        now = self._clock()
        if (
            self._pending_delegation is None
            and self._active_delegation_id is None
            and self._pending_user_fragments
        ):
            self._pending_user_fragments.clear()
            self._current_user_utterance_id = self._allocate_utterance_id("user")

        if self._history and self._history[-1].speaker != "assistant":
            self._current_assistant_utterance_id = self._allocate_utterance_id("assistant")

        fragment = TranscriptFragment(
            utterance_id=self._current_assistant_utterance_id,
            speaker="assistant",
            text=cleaned,
            start_ms=start_ms,
            end_ms=end_ms,
            item_id=item_id,
            received_at=now,
        )
        self._append_history(fragment)
        return fragment

    def on_delegation_created(self, delegation_id: str) -> None:
        """Begin (or update) the settle hold for a newly arrived ``delegation.created``."""
        now = self._clock()
        self._aside_deadline = None

        if self._pending_delegation is None:
            self._pending_delegation = _PendingDelegation(
                delegation_id=delegation_id,
                utterance_id=self._current_user_utterance_id,
                created_at=now,
                settle_deadline=now + self._delegation_settle_s,
                max_deadline=now + self._delegation_hold_max_s,
            )
        else:
            # Keep original created_at / max_deadline so repeated triggers stay bounded,
            # while adopting the latest delegation_id for reply routing.
            self._pending_delegation.delegation_id = delegation_id
            self._pending_delegation.settle_deadline = min(
                now + self._delegation_settle_s,
                self._pending_delegation.max_deadline,
            )

    def set_active_delegation(self, delegation_id: str | None) -> None:
        """Mark the currently executing Hermes delegation (or ``None`` when idle)."""
        self._active_delegation_id = delegation_id
        if delegation_id is None:
            self._aside_deadline = None

    def clear_active_delegation(self) -> None:
        """Clear active delegation state after completion or interruption."""
        self.set_active_delegation(None)

    def next_deadline(self) -> float | None:
        """Return the earliest monotonic timestamp when a delegation or aside becomes due."""
        if self._pending_delegation is not None:
            return min(
                self._pending_delegation.settle_deadline,
                self._pending_delegation.max_deadline,
            )
        if (
            self._active_delegation_id is not None
            and self._aside_deadline is not None
            and self._pending_user_fragments
        ):
            return self._aside_deadline
        return None

    def time_until_next_deadline(self) -> float | None:
        """Return remaining seconds until the next settle deadline, or ``None``."""
        deadline = self.next_deadline()
        if deadline is None:
            return None
        return max(0.0, deadline - self._clock())

    def poll_due(
        self,
        *,
        force: bool = False,
        room_header: str | None = None,
    ) -> SettledDelegation | SettledAside | None:
        """Check whether a held delegation or mid-delegation aside has settled."""
        now = self._clock()

        if self._pending_delegation is not None:
            pending = self._pending_delegation
            due_at = min(pending.settle_deadline, pending.max_deadline)
            if force or now >= due_at:
                fragments = tuple(self._pending_user_fragments)
                prompt = _join_fragments(self._pending_user_fragments)
                voice_context = self.build_voice_context(room_header=room_header)
                held_s = max(0.0, now - pending.created_at)

                self._pending_delegation = None
                self._pending_user_fragments.clear()
                self._aside_deadline = None
                self._active_delegation_id = pending.delegation_id
                self._current_user_utterance_id = self._allocate_utterance_id("user")

                return SettledDelegation(
                    delegation_id=pending.delegation_id,
                    utterance_id=pending.utterance_id,
                    prompt=prompt,
                    voice_context=voice_context,
                    fragments=fragments,
                    held_s=held_s,
                )
            return None

        if (
            self._active_delegation_id is not None
            and self._aside_deadline is not None
            and self._pending_user_fragments
            and (force or now >= self._aside_deadline)
        ):
            fragments = tuple(self._pending_user_fragments)
            text = _join_fragments(self._pending_user_fragments)
            utt_id = fragments[0].utterance_id
            active_id = self._active_delegation_id

            self._pending_user_fragments.clear()
            self._aside_deadline = None
            self._current_user_utterance_id = self._allocate_utterance_id("user")

            return SettledAside(
                utterance_id=utt_id,
                text=text,
                active_delegation_id=active_id,
                fragments=fragments,
            )

        return None

    def build_voice_context(
        self,
        *,
        room_header: str | None = None,
    ) -> str:
        """Format recent user & assistant utterances strictly within ``voice_context_max_chars``."""
        budget = self._voice_context_max_chars
        header = room_header.strip() if room_header and room_header.strip() else ""

        # Merge consecutive fragments that share the same utterance_id & speaker into lines.
        lines: list[str] = []
        current_key: tuple[str, Speaker] | None = None
        current_parts: list[str] = []

        for frag in self._history:
            key = (frag.utterance_id, frag.speaker)
            if key == current_key:
                current_parts.append(frag.text)
            else:
                if current_key is not None and current_parts:
                    label = "User" if current_key[1] == "user" else "Assistant"
                    lines.append(f"{label}: {_join_text_parts(current_parts)}")
                current_key = key
                current_parts = [frag.text]

        if current_key is not None and current_parts:
            label = "User" if current_key[1] == "user" else "Assistant"
            lines.append(f"{label}: {_join_text_parts(current_parts)}")

        if header:
            if len(header) >= budget:
                return header[:budget]
            remaining = budget - len(header) - 1  # newline separator
        else:
            remaining = budget

        selected_reversed: list[str] = []
        used = 0
        for line in reversed(lines):
            sep = 1 if selected_reversed else 0
            needed = len(line) + sep
            if used + needed <= remaining:
                selected_reversed.append(line)
                used += needed
            else:
                if not selected_reversed and remaining > 0:
                    # Keep the tail of the single newest line if it alone exceeds remaining budget.
                    selected_reversed.append(line[-remaining:])
                break

        transcript_block = "\n".join(reversed(selected_reversed))
        if header and transcript_block:
            result = f"{header}\n{transcript_block}"
        elif header:
            result = header
        else:
            result = transcript_block
        return result[:budget]

    def clear_pending_fragments(self) -> None:
        """Clear buffered pre-boundary user fragments while preserving ``active_delegation_id``."""
        self._pending_user_fragments.clear()
        self._pending_delegation = None
        self._aside_deadline = None
        self._current_user_utterance_id = self._allocate_utterance_id("user")

    def reset_pending(self) -> None:
        """Clear pending/held delegation and aside state while keeping bounded history."""
        self._pending_user_fragments.clear()
        self._pending_delegation = None
        self._active_delegation_id = None
        self._aside_deadline = None
        self._current_user_utterance_id = self._allocate_utterance_id("user")

    def reset(self) -> None:
        """Clear all history and pending state."""
        self._history.clear()
        self._history_chars = 0
        self.reset_pending()
