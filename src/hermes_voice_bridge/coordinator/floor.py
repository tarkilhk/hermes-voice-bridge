"""Voice floor tracking and progress update cadence during slow delegations.

Mirrors upstream Hermes Desktop ``apps/desktop/src/lib/voice-live-floor.ts`` timing logic:
- Holds tool/status notes while idle so GPT-Live never receives unprompted ``commentary``
  that would cause unsolicited speech.
- Delivers held notes only when the user begins speaking or when ``ProgressCadence`` fires
  during a quiet period of an active Delegation.
- Backs off unchanged status progress updates using configurable intervals
  (default: 12s, then 20s * 2^min(unchanged_emits, 2) -> 12s, 52s, 132s, 212s, 292s),
  resetting cadence back to 20s whenever tool status changes.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

DEFAULT_FIRST_PROGRESS_S = 12.0
DEFAULT_PROGRESS_INTERVAL_S = 20.0
DEFAULT_MAX_DOUBLINGS = 2

DEFAULT_USER_ACTIVE_S = 0.8
DEFAULT_QUIET_AFTER_MOUTH_S = 0.6
DEFAULT_QUIET_AFTER_USER_S = 1.5

_UNSET: Any = object()


def _normalize_note(note: str | None) -> str | None:
    if note is None:
        return None
    cleaned = " ".join(note.split()).strip()
    return cleaned or None


def format_hermes_status_note(method: str, params: Mapping[str, Any]) -> str | None:
    """Extract a concise, human-readable status note from a Hermes streaming event."""
    if method == "tool.start":
        summary = _first_non_empty_str(params, ("summary", "label", "description", "message"))
        tool = _first_non_empty_str(params, ("tool", "name", "tool_name"))
        if summary:
            return summary
        if tool:
            return f"running {tool}"
        return "running a tool"

    if method == "tool.progress":
        detail = _first_non_empty_str(params, ("message", "progress", "detail", "status", "summary"))
        tool = _first_non_empty_str(params, ("tool", "name", "tool_name"))
        if detail and tool and tool.lower() not in detail.lower():
            return f"{tool}: {detail}"
        if detail:
            return detail
        if tool:
            return f"still running {tool}"
        return None

    if method == "tool.complete":
        summary = _first_non_empty_str(params, ("summary", "message"))
        tool = _first_non_empty_str(params, ("tool", "name", "tool_name"))
        if summary:
            return summary
        if tool:
            return f"finished {tool}"
        return "finished tool step"

    if method == "status.update":
        detail = _first_non_empty_str(params, ("text", "message", "detail", "summary", "status"))
        if not detail:
            return None
        if detail.lower() in ("idle", "ready", "done", "completed"):
            return None
        return detail

    return None


def _first_non_empty_str(params: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = params.get(key)
        if isinstance(value, str):
            cleaned = _normalize_note(value)
            if cleaned:
                return cleaned
    return None


def progress_instruction(note: str | None) -> str:
    """Build a brief quiet commentary instruction prompting the Voice to give a progress update."""
    normalized = _normalize_note(note)
    if normalized:
        return (
            "Give the user one brief, natural sentence letting them know you are still working "
            f"on their request ({normalized}). Do not invent results or ask unnecessary questions."
        )
    return (
        "Give the user one brief, natural sentence letting them know you are still working "
        "on their request. Do not invent results or ask unnecessary questions."
    )


def held_note_commentary(note: str) -> str:
    """Build a quiet background context note delivered only when the user begins speaking."""
    normalized = _normalize_note(note) or note.strip()
    return (
        f"Background status from Hermes: {normalized}. "
        "Use this only as context if the user asks what is happening."
    )


class ProgressCadence:
    """Tracks when the next quiet progress update is due during an active Delegation.

    With default parameters (``first_progress_s=12.0``, ``progress_interval_s=20.0``,
    ``max_doublings=2``) and unchanged task status over 5 simulated minutes of quiet,
    updates become due at 12, 52, 132, 212, and 292 seconds.
    When tool status changes after an update, cadence resets to ``progress_interval_s`` (20s).
    """

    def __init__(
        self,
        *,
        first_progress_s: float = DEFAULT_FIRST_PROGRESS_S,
        progress_interval_s: float = DEFAULT_PROGRESS_INTERVAL_S,
        max_doublings: int = DEFAULT_MAX_DOUBLINGS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if first_progress_s <= 0:
            raise ValueError(f"first_progress_s must be positive, got {first_progress_s}")
        if progress_interval_s <= 0:
            raise ValueError(f"progress_interval_s must be positive, got {progress_interval_s}")
        if max_doublings < 0:
            raise ValueError(f"max_doublings must be non-negative, got {max_doublings}")

        self._first_progress_s = first_progress_s
        self._progress_interval_s = progress_interval_s
        self._max_doublings = max_doublings
        self._clock = clock

        self._active = False
        self._started_at: float | None = None
        self._last_emitted_at: float | None = None
        self._last_emitted_status: str | None = None
        self._current_status: str | None = None
        self._same_status_emits = 0
        self._status_changed_since_emit = False

    @property
    def first_progress_s(self) -> float:
        return self._first_progress_s

    @property
    def progress_interval_s(self) -> float:
        return self._progress_interval_s

    @property
    def max_doublings(self) -> int:
        return self._max_doublings

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def current_status(self) -> str | None:
        return self._current_status

    @property
    def emit_count_for_status(self) -> int:
        return self._same_status_emits

    def start(self, now: float | None = None, *, status: str | None = None) -> None:
        """Start tracking progress cadence for a newly started Delegation."""
        t = self._clock() if now is None else now
        self._active = True
        self._started_at = t
        self._last_emitted_at = None
        self._last_emitted_status = None
        self._current_status = _normalize_note(status)
        self._same_status_emits = 0
        self._status_changed_since_emit = False

    def stop(self) -> None:
        """Stop tracking progress cadence when the Delegation ends or closes."""
        self._active = False
        self._started_at = None
        self._last_emitted_at = None
        self._last_emitted_status = None
        self._current_status = None
        self._same_status_emits = 0
        self._status_changed_since_emit = False

    def reset(self) -> None:
        """Alias for ``stop()``."""
        self.stop()

    def update_status(self, status: str | None) -> bool:
        """Record a new Hermes tool/status note, resetting backoff if the status changed."""
        normalized = _normalize_note(status)
        if not self._active:
            return False
        if normalized == self._current_status:
            return False
        self._current_status = normalized
        if self._last_emitted_at is not None:
            self._same_status_emits = 0
            self._status_changed_since_emit = True
        return True

    def next_interval_s(self, *, status: str | None = _UNSET) -> float:
        """Return the active interval before the next progress update becomes due."""
        if not self._active or self._last_emitted_at is None:
            return self._first_progress_s

        effective_status = self._current_status if status is _UNSET else _normalize_note(status)
        if self._status_changed_since_emit or effective_status != self._last_emitted_status:
            return self._progress_interval_s

        doublings = min(self._same_status_emits, self._max_doublings)
        return self._progress_interval_s * (2**doublings)

    def next_due_at(self, *, status: str | None = _UNSET) -> float | None:
        """Return the monotonic timestamp at which the next progress update is due."""
        if not self._active or self._started_at is None:
            return None
        base = self._started_at if self._last_emitted_at is None else self._last_emitted_at
        return base + self.next_interval_s(status=status)

    def time_until_due(self, now: float | None = None, *, status: str | None = _UNSET) -> float | None:
        """Return seconds remaining until the next progress update is due, or ``None``."""
        due_at = self.next_due_at(status=status)
        if due_at is None:
            return None
        t = self._clock() if now is None else now
        return max(0.0, due_at - t)

    def due(self, now: float | None = None, *, status: str | None = _UNSET) -> bool:
        """Return True if a progress update is due at timestamp ``now``."""
        if not self._active:
            return False
        due_at = self.next_due_at(status=status)
        if due_at is None:
            return False
        t = self._clock() if now is None else now
        return t >= due_at

    def mark_emitted(self, now: float | None = None, *, status: str | None = _UNSET) -> None:
        """Record that a progress update was emitted at ``now`` for ``status``."""
        if not self._active:
            return
        t = self._clock() if now is None else now
        effective_status = self._current_status if status is _UNSET else _normalize_note(status)
        if (
            self._last_emitted_at is None
            or self._status_changed_since_emit
            or effective_status != self._last_emitted_status
        ):
            self._same_status_emits = 1
        else:
            self._same_status_emits += 1

        self._last_emitted_at = t
        self._last_emitted_status = effective_status
        self._current_status = effective_status
        self._status_changed_since_emit = False


class VoiceFloor:
    """Tracks conversational floor occupancy and held tool status notes.

    Prevents unprompted ``commentary`` appends while idle and ensures progress updates
    only fire once both the user and assistant have been quiet long enough.
    """

    def __init__(
        self,
        *,
        user_active_s: float = DEFAULT_USER_ACTIVE_S,
        quiet_after_mouth_s: float = DEFAULT_QUIET_AFTER_MOUTH_S,
        quiet_after_user_s: float = DEFAULT_QUIET_AFTER_USER_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if user_active_s < 0:
            raise ValueError(f"user_active_s must be non-negative, got {user_active_s}")
        if quiet_after_mouth_s < 0:
            raise ValueError(f"quiet_after_mouth_s must be non-negative, got {quiet_after_mouth_s}")
        if quiet_after_user_s < 0:
            raise ValueError(f"quiet_after_user_s must be non-negative, got {quiet_after_user_s}")

        self._user_active_s = user_active_s
        self._quiet_after_mouth_s = quiet_after_mouth_s
        self._quiet_after_user_s = quiet_after_user_s
        self._clock = clock

        self._last_user_speech_at: float | None = None
        self._last_mouth_activity_at: float | None = None
        self._mouth_speaking = False
        self._delegation_active = False
        self._held_note: str | None = None
        self._note_pending_delivery = False

    @property
    def user_active_s(self) -> float:
        return self._user_active_s

    @property
    def quiet_after_mouth_s(self) -> float:
        return self._quiet_after_mouth_s

    @property
    def quiet_after_user_s(self) -> float:
        return self._quiet_after_user_s

    @property
    def delegation_active(self) -> bool:
        return self._delegation_active

    @property
    def mouth_speaking(self) -> bool:
        return self._mouth_speaking

    @property
    def held_note(self) -> str | None:
        return self._held_note

    @property
    def has_undelivered_note(self) -> bool:
        return self._delegation_active and self._note_pending_delivery and self._held_note is not None

    def on_delegation_started(self) -> None:
        """Mark a Delegation active and reset any prior held tool note."""
        self._delegation_active = True
        self._held_note = None
        self._note_pending_delivery = False

    def on_delegation_completed(self) -> None:
        """Mark the Delegation finished and discard any held tool note."""
        self._delegation_active = False
        self._held_note = None
        self._note_pending_delivery = False

    def hold_note(self, note: str | None) -> bool:
        """Hold the newest tool status note during an active Delegation (ignored while idle)."""
        if not self._delegation_active:
            return False
        normalized = _normalize_note(note)
        if not normalized or normalized == self._held_note:
            return False
        self._held_note = normalized
        self._note_pending_delivery = True
        return True

    def mark_note_delivered(self) -> None:
        """Mark the current held note as delivered while retaining it for progress updates."""
        self._note_pending_delivery = False

    def on_user_speech(self, now: float | None = None) -> str | None:
        """Record user speech activity and return an undelivered held note if a Delegation is active."""
        t = self._clock() if now is None else now
        self._last_user_speech_at = t
        if self._delegation_active and self._note_pending_delivery and self._held_note is not None:
            self._note_pending_delivery = False
            return self._held_note
        return None

    def on_assistant_speech(self, now: float | None = None) -> None:
        """Record that the Voice began or continued speaking."""
        t = self._clock() if now is None else now
        self._mouth_speaking = True
        self._last_mouth_activity_at = t

    def on_playback_done(self, now: float | None = None) -> None:
        """Record that room speaker playback has finished."""
        t = self._clock() if now is None else now
        self._mouth_speaking = False
        self._last_mouth_activity_at = t

    def on_barge_in(self, now: float | None = None) -> None:
        """Record that assistant playback was flushed by user barge-in."""
        t = self._clock() if now is None else now
        self._mouth_speaking = False
        self._last_mouth_activity_at = t

    def is_user_active(self, now: float | None = None) -> bool:
        """Return True if the user spoke within ``user_active_s``."""
        if self._last_user_speech_at is None:
            return False
        t = self._clock() if now is None else now
        return (t - self._last_user_speech_at) < self._user_active_s

    def is_mouth_quiet(self, now: float | None = None) -> bool:
        """Return True if the Voice is not speaking and ``quiet_after_mouth_s`` has elapsed."""
        if self._mouth_speaking:
            return False
        if self._last_mouth_activity_at is None:
            return True
        t = self._clock() if now is None else now
        return (t - self._last_mouth_activity_at) >= self._quiet_after_mouth_s

    def is_user_quiet(self, now: float | None = None) -> bool:
        """Return True if ``quiet_after_user_s`` has elapsed since the user last spoke."""
        if self._last_user_speech_at is None:
            return True
        t = self._clock() if now is None else now
        return (t - self._last_user_speech_at) >= self._quiet_after_user_s

    def is_quiet(self, now: float | None = None) -> bool:
        """Return True when both the Voice and user are quiet enough for a progress update."""
        t = self._clock() if now is None else now
        return (
            self.is_mouth_quiet(t)
            and self.is_user_quiet(t)
            and not self.is_user_active(t)
        )

    def time_until_quiet(self, now: float | None = None) -> float | None:
        """Return seconds remaining until the floor is quiet, or ``None`` if actively speaking."""
        if self._mouth_speaking:
            return None
        t = self._clock() if now is None else now
        remaining = 0.0
        if self._last_mouth_activity_at is not None:
            mouth_rem = (self._last_mouth_activity_at + self._quiet_after_mouth_s) - t
            remaining = max(remaining, mouth_rem)
        if self._last_user_speech_at is not None:
            user_quiet_rem = (self._last_user_speech_at + self._quiet_after_user_s) - t
            user_active_rem = (self._last_user_speech_at + self._user_active_s) - t
            remaining = max(remaining, user_quiet_rem, user_active_rem)
        return max(0.0, remaining)

    def reset(self) -> None:
        """Reset all floor state when a Live voice connection ends."""
        self._last_user_speech_at = None
        self._last_mouth_activity_at = None
        self._mouth_speaking = False
        self._delegation_active = False
        self._held_note = None
        self._note_pending_delivery = False
