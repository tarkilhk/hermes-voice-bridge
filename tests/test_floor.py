"""Unit tests for VoiceFloor and ProgressCadence timing and held-note rules."""

from __future__ import annotations

import pytest

from hermes_voice_bridge.coordinator.floor import (
    DEFAULT_FIRST_PROGRESS_S,
    DEFAULT_MAX_DOUBLINGS,
    DEFAULT_PROGRESS_INTERVAL_S,
    DEFAULT_QUIET_AFTER_MOUTH_S,
    DEFAULT_QUIET_AFTER_USER_S,
    DEFAULT_USER_ACTIVE_S,
    ProgressCadence,
    VoiceFloor,
    format_hermes_status_note,
    held_note_commentary,
    progress_instruction,
)


class FakeClock:
    def __init__(self, initial: float = 0.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, delta_s: float) -> float:
        self.now += delta_s
        return self.now


def test_progress_cadence_five_minutes_unchanged_status_matches_upstream() -> None:
    """Five simulated minutes of quiet with unchanged status fires at 12, 52, 132, 212, 292s."""
    clock = FakeClock(0.0)
    cadence = ProgressCadence(clock=clock)
    assert cadence.first_progress_s == DEFAULT_FIRST_PROGRESS_S == 12.0
    assert cadence.progress_interval_s == DEFAULT_PROGRESS_INTERVAL_S == 20.0
    assert cadence.max_doublings == DEFAULT_MAX_DOUBLINGS == 2

    cadence.start(status="running slow_search")
    emitted_at: list[float] = []

    # Simulate 300 seconds in 0.5s steps with unchanged status.
    for _ in range(601):
        if cadence.due():
            emitted_at.append(round(clock.now, 6))
            cadence.mark_emitted()
        clock.advance(0.5)

    assert emitted_at == [12.0, 52.0, 132.0, 212.0, 292.0]


def test_progress_cadence_resets_backoff_when_status_changes() -> None:
    """Changing tool status resets backoff interval back to progress_interval_s (20s)."""
    clock = FakeClock(0.0)
    cadence = ProgressCadence(clock=clock)
    cadence.start(status="running web_search")

    # First emit at 12s.
    clock.advance(12.0)
    assert cadence.due() is True
    cadence.mark_emitted()
    assert cadence.next_due_at() == 52.0  # 12 + 40 on unchanged status

    # Status changes at 20s -> resets interval from 40s back to 20s (due at 12 + 20 = 32s).
    clock.advance(8.0)  # t = 20.0
    assert cadence.update_status("reading retrieved documents") is True
    assert cadence.next_interval_s() == 20.0
    assert cadence.next_due_at() == 32.0

    clock.advance(11.9)  # t = 31.9
    assert cadence.due() is False
    clock.advance(0.1)  # t = 32.0
    assert cadence.due() is True
    cadence.mark_emitted()

    # After emitting the new status, unchanged backoff resumes (32 + 40 = 72s, then 72 + 80 = 152s).
    assert cadence.next_due_at() == 72.0
    clock.advance(40.0)  # t = 72.0
    assert cadence.due() is True
    cadence.mark_emitted()
    assert cadence.next_due_at() == 152.0

    # Another status change resets backoff from 80s back to 20s (72 + 20 = 92s).
    clock.advance(10.0)  # t = 82.0
    assert cadence.update_status("summarizing findings") is True
    assert cadence.next_due_at() == 92.0


def test_progress_cadence_inactive_and_validation() -> None:
    clock = FakeClock(10.0)
    cadence = ProgressCadence(clock=clock)
    assert cadence.is_active is False
    assert cadence.due() is False
    assert cadence.next_due_at() is None
    assert cadence.time_until_due() is None
    assert cadence.update_status("ignored while inactive") is False

    cadence.start()
    assert cadence.time_until_due() == 12.0
    clock.advance(5.0)
    assert cadence.time_until_due() == 7.0
    cadence.stop()
    assert cadence.is_active is False
    assert cadence.due() is False

    with pytest.raises(ValueError):
        ProgressCadence(first_progress_s=0)
    with pytest.raises(ValueError):
        ProgressCadence(progress_interval_s=-1)
    with pytest.raises(ValueError):
        ProgressCadence(max_doublings=-1)


def test_voice_floor_quiet_windows_and_user_active_timing() -> None:
    """Verify default quiet windows: user_active=0.8s, quiet_after_mouth=0.6s, quiet_after_user=1.5s."""
    clock = FakeClock(100.0)
    floor = VoiceFloor(clock=clock)
    assert floor.user_active_s == DEFAULT_USER_ACTIVE_S == 0.8
    assert floor.quiet_after_mouth_s == DEFAULT_QUIET_AFTER_MOUTH_S == 0.6
    assert floor.quiet_after_user_s == DEFAULT_QUIET_AFTER_USER_S == 1.5
    assert floor.is_quiet() is True

    # Assistant starts speaking -> not quiet until playback_done + 0.6s.
    floor.on_assistant_speech()
    assert floor.is_quiet() is False
    assert floor.time_until_quiet() is None

    clock.advance(2.0)
    floor.on_playback_done()
    assert floor.is_mouth_quiet() is False
    assert floor.is_quiet() is False
    assert pytest.approx(floor.time_until_quiet(), abs=1e-6) == 0.6

    clock.advance(0.59)
    assert floor.is_quiet() is False
    clock.advance(0.01)
    assert floor.is_mouth_quiet() is True
    assert floor.is_quiet() is True

    # User speaks -> user_active for 0.8s, quiet_after_user for 1.5s.
    floor.on_user_speech()
    assert floor.is_user_active() is True
    assert floor.is_user_quiet() is False
    assert floor.is_quiet() is False

    clock.advance(0.79)
    assert floor.is_user_active() is True
    assert floor.is_quiet() is False

    clock.advance(0.01)  # 0.8s elapsed
    assert floor.is_user_active() is False
    assert floor.is_user_quiet() is False
    assert floor.is_quiet() is False
    assert pytest.approx(floor.time_until_quiet(), abs=1e-6) == 0.7

    clock.advance(0.7)  # 1.5s elapsed
    assert floor.is_user_quiet() is True
    assert floor.is_quiet() is True
    assert floor.time_until_quiet() == 0.0


def test_voice_floor_held_note_never_delivered_when_idle_and_delivered_once_on_user_speech() -> None:
    """Held notes are ignored while idle and flushed once when the user starts speaking."""
    clock = FakeClock(0.0)
    floor = VoiceFloor(clock=clock)

    # Idle: hold_note is ignored so unprompted commentary never fires.
    assert floor.hold_note("running tool_a") is False
    assert floor.held_note is None
    assert floor.on_user_speech() is None

    # Active Delegation: tool notes are held quietly until user starts speaking.
    floor.on_delegation_started()
    assert floor.hold_note("running web_search") is True
    assert floor.has_undelivered_note is True
    assert floor.held_note == "running web_search"

    # Newer note replaces older held note before user speaks.
    assert floor.hold_note("reading calendar") is True
    assert floor.held_note == "reading calendar"

    # Duplicate note is a no-op.
    assert floor.hold_note("reading calendar") is False

    # User starts speaking -> returns the held note once.
    delivered = floor.on_user_speech()
    assert delivered == "reading calendar"
    assert floor.has_undelivered_note is False
    # Retained as current status for future progress cadence updates.
    assert floor.held_note == "reading calendar"

    # Subsequent user speech fragment does not redundantly re-deliver the same note.
    clock.advance(0.2)
    assert floor.on_user_speech() is None

    # A new status update becomes deliverable again.
    assert floor.hold_note("compiling summary") is True
    assert floor.has_undelivered_note is True
    assert floor.on_user_speech() == "compiling summary"

    # Delegation completion clears held note cleanly.
    floor.on_delegation_completed()
    assert floor.held_note is None
    assert floor.has_undelivered_note is False
    assert floor.hold_note("late status") is False


def test_status_note_formatting_and_instructions() -> None:
    assert format_hermes_status_note("tool.start", {"tool": "web_search"}) == "running web_search"
    assert (
        format_hermes_status_note("tool.progress", {"tool": "calendar", "message": "scanning May"})
        == "calendar: scanning May"
    )
    assert format_hermes_status_note("tool.complete", {"tool": "web_search"}) == "finished web_search"
    assert format_hermes_status_note("status.update", {"status": "searching docs"}) == "searching docs"
    assert format_hermes_status_note("status.update", {"status": "idle"}) is None

    assert "running web_search" in progress_instruction("running web_search")
    assert "still working" in progress_instruction(None)
    assert "running web_search" in held_note_commentary("running web_search")
