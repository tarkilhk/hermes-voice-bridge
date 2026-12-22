"""Room conversation continuity, inactivity expiry, and bounded GPT-Live history replay.

Preserves Hermes's existing **Long-term memory** behavior purely through Hermes's
normal session interfaces (``session.create``, ``session.resume``, ``session.detach``).
This module contains no Hindsight integration and maintains no separate memory store;
optional JSON persistence stores only room-to-session IDs and activity timestamps.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from hermes_voice_bridge.config import (
    DEFAULT_ROOM_INACTIVITY_TIMEOUT_S,
    DEFAULT_VOICE_CONTEXT_MAX_CHARS,
    BridgeConfig,
)
from hermes_voice_bridge.coordinator.session import RoomSessionHandle
from hermes_voice_bridge.errors import HermesRpcError
from hermes_voice_bridge.hermes.client import HermesClient

logger = logging.getLogger(__name__)

DEFAULT_LIVE_HISTORY_MAX_MESSAGES = 24
DEFAULT_LIVE_HISTORY_MAX_CHARS = DEFAULT_VOICE_CONTEXT_MAX_CHARS
OVERSIZED_TURN_GAP_NOTE = "[Message omitted due to length]"

_STATE_SCHEMA_VERSION = 1


def _extract_message_text(row: Mapping[str, Any]) -> str:
    """Extract plain text from a stored Hermes transcript message row."""
    content = row.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                cleaned = item.strip()
                if cleaned:
                    parts.append(cleaned)
            elif isinstance(item, Mapping):
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
        return "\n".join(parts).strip()

    text_field = row.get("text")
    if isinstance(text_field, str):
        return text_field.strip()
    return ""


def _build_history_item(role: str, text: str) -> dict[str, Any]:
    content_type = "input_text" if role == "user" else "output_text"
    return {
        "type": "message",
        "role": role,
        "content": [{"type": content_type, "text": text}],
    }


def to_live_history(
    messages: Sequence[Mapping[str, Any]] | None,
    max_messages: int = DEFAULT_LIVE_HISTORY_MAX_MESSAGES,
    max_chars: int = DEFAULT_LIVE_HISTORY_MAX_CHARS,
) -> list[dict[str, Any]]:
    """Convert stored Hermes transcript rows into bounded GPT-Live ``history`` items.

    Matches upstream ``apps/desktop/src/lib/voice-live.ts`` behavior:
    - Retains only ``user`` (``input_text``) and ``assistant`` (``output_text``) turns.
    - Selects the newest turns fitting within ``max_messages`` and ``max_chars``.
    - Skips single turns that exceed ``max_chars`` with a concise gap note
      (collapsing consecutive oversized turns) while preserving surrounding turns.
    - Returns items in chronological (oldest-to-newest) order.
    """
    if max_messages < 0:
        raise ValueError(f"max_messages must be non-negative, got {max_messages}")
    if max_chars < 0:
        raise ValueError(f"max_chars must be non-negative, got {max_chars}")
    if not messages or max_messages == 0 or max_chars == 0:
        return []

    normalized: list[tuple[str, str]] = []
    for row in messages:
        if not isinstance(row, Mapping):
            continue
        role = row.get("role")
        if role not in ("user", "assistant"):
            continue
        text = _extract_message_text(row)
        if not text:
            continue
        normalized.append((role, text))

    if not normalized:
        return []

    selected_reversed: list[tuple[str, str, bool]] = []
    used_chars = 0

    for role, text in reversed(normalized):
        if len(selected_reversed) >= max_messages:
            break

        remaining = max_chars - used_chars
        if len(text) <= remaining:
            selected_reversed.append((role, text, False))
            used_chars += len(text)
            continue

        if len(text) > max_chars:
            # Turn alone exceeds total budget: skip it and insert a single gap note if space allows.
            already_has_gap = bool(selected_reversed and selected_reversed[-1][2])
            if (
                not already_has_gap
                and len(OVERSIZED_TURN_GAP_NOTE) <= remaining
                and len(selected_reversed) < max_messages
            ):
                selected_reversed.append((role, OVERSIZED_TURN_GAP_NOTE, True))
                used_chars += len(OVERSIZED_TURN_GAP_NOTE)
            continue

        # Normal older turn does not fit in the remaining character budget.
        break

    selected_reversed.reverse()
    return [_build_history_item(role, text) for role, text, _ in selected_reversed]


def _extract_str(mapping: Mapping[str, Any], key: str) -> str | None:
    value = mapping.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _extract_snapshot_messages(snapshot: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Extract stored transcript rows from a Hermes ``session.resume`` response."""
    for key in ("messages", "transcript", "history"):
        candidate = snapshot.get(key)
        if isinstance(candidate, list):
            return [row for row in candidate if isinstance(row, Mapping)]

    for container_key in ("session", "snapshot"):
        nested = snapshot.get(container_key)
        if isinstance(nested, Mapping):
            for key in ("messages", "transcript", "history"):
                candidate = nested.get(key)
                if isinstance(candidate, list):
                    return [row for row in candidate if isinstance(row, Mapping)]
    return []


def _parse_optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _parse_optional_str(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


@dataclass(slots=True)
class RoomState:
    """Durable per-room conversation mapping and inactivity metadata.

    Stores only Hermes session identifiers, device identity, and timestamps —
    never audio, transcripts, or Long-term memory. Includes ``background_*``
    fields ready for Ticket 5 multi-room handoff and Background conversation return.
    """

    room_id: str
    active_session_id: str | None = None
    active_last_activity_at: float | None = None
    last_device_id: str | None = None
    background_session_id: str | None = None
    background_last_activity_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize only session IDs, room/device identity, and activity timestamps."""
        return {
            "room_id": self.room_id,
            "active_session_id": self.active_session_id,
            "active_last_activity_at": self.active_last_activity_at,
            "last_device_id": self.last_device_id,
            "background_session_id": self.background_session_id,
            "background_last_activity_at": self.background_last_activity_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RoomState:
        room_id = _parse_optional_str(data.get("room_id"))
        if room_id is None:
            raise ValueError(f"Persisted RoomState missing valid room_id: {data!r}")
        return cls(
            room_id=room_id,
            active_session_id=_parse_optional_str(data.get("active_session_id")),
            active_last_activity_at=_parse_optional_float(data.get("active_last_activity_at")),
            last_device_id=_parse_optional_str(data.get("last_device_id")),
            background_session_id=_parse_optional_str(data.get("background_session_id")),
            background_last_activity_at=_parse_optional_float(
                data.get("background_last_activity_at")
            ),
        )


class RoomCoordinator:
    """Manages Room conversation continuity, inactivity expiry, and room context metadata.

    Implements ``RoomSessionProvider`` for ``VoiceCoordinator``. Resumes a room's
    existing Hermes thread across Live voice connections while within
    ``inactivity_timeout_s``, and starts a fresh Hermes thread after expiry via
    ``session.detach`` + ``session.create`` without deleting Hermes chat history or
    touching Hermes's Long-term memory.
    """

    def __init__(
        self,
        *,
        inactivity_timeout_s: float = DEFAULT_ROOM_INACTIVITY_TIMEOUT_S,
        clock: Callable[[], float] | None = None,
        state_path: Path | str | None = None,
        history_max_messages: int = DEFAULT_LIVE_HISTORY_MAX_MESSAGES,
        history_max_chars: int = DEFAULT_LIVE_HISTORY_MAX_CHARS,
    ) -> None:
        if inactivity_timeout_s <= 0:
            raise ValueError(
                f"inactivity_timeout_s must be positive, got {inactivity_timeout_s}"
            )
        if history_max_messages < 0:
            raise ValueError(
                f"history_max_messages must be non-negative, got {history_max_messages}"
            )
        if history_max_chars < 0:
            raise ValueError(
                f"history_max_chars must be non-negative, got {history_max_chars}"
            )

        self._inactivity_timeout_s = float(inactivity_timeout_s)
        self._state_path: Path | None = Path(state_path) if state_path is not None else None
        if clock is not None:
            self._clock = clock
        else:
            # Use wall clock when persisting timestamps across restarts; monotonic otherwise.
            self._clock = time.time if self._state_path is not None else time.monotonic

        self._history_max_messages = history_max_messages
        self._history_max_chars = history_max_chars

        self._rooms: dict[str, RoomState] = {}
        # Ephemeral runtime session_id per room (in case Hermes runtime ID != stored_session_id).
        self._active_runtime_ids: dict[str, str] = {}

        if self._state_path is not None:
            self._load_state()

    @classmethod
    def from_config(
        cls,
        config: BridgeConfig,
        *,
        clock: Callable[[], float] | None = None,
        state_path: Path | str | None = None,
    ) -> RoomCoordinator:
        """Create a ``RoomCoordinator`` configured from ``BridgeConfig``."""
        return cls(
            inactivity_timeout_s=config.room_inactivity_timeout_s,
            clock=clock,
            state_path=state_path,
            history_max_chars=config.voice_context_max_chars,
        )

    @property
    def inactivity_timeout_s(self) -> float:
        return self._inactivity_timeout_s

    @property
    def state_path(self) -> Path | None:
        return self._state_path

    @property
    def history_max_messages(self) -> int:
        return self._history_max_messages

    @property
    def history_max_chars(self) -> int:
        return self._history_max_chars

    def is_session_expired(
        self,
        last_activity_at: float | None,
        *,
        now: float | None = None,
    ) -> bool:
        """Return True if ``last_activity_at`` is missing or outside ``inactivity_timeout_s``."""
        if last_activity_at is None:
            return True
        current = self._clock() if now is None else now
        return (current - last_activity_at) >= self._inactivity_timeout_s

    def is_room_active(self, room_id: str) -> bool:
        """Return True if ``room_id`` has an unexpired active Room conversation."""
        state = self._rooms.get(room_id)
        if state is None or state.active_session_id is None:
            return False
        return not self.is_session_expired(state.active_last_activity_at)

    def is_background_active(self, room_id: str) -> bool:
        """Return True if ``room_id`` has an unexpired Background conversation."""
        state = self._rooms.get(room_id)
        if state is None or state.background_session_id is None:
            return False
        return not self.is_session_expired(state.background_last_activity_at)

    def get_room_state(self, room_id: str) -> RoomState | None:
        """Return a defensive copy of ``RoomState`` for ``room_id``, or ``None`` if unknown."""
        state = self._rooms.get(room_id)
        return replace(state) if state is not None else None

    def list_active_rooms(self, *, include_expired: bool = False) -> list[RoomState]:
        """Return defensive copies of rooms that currently hold an active Room conversation."""
        now = self._clock()
        result: list[RoomState] = []
        for room_id in sorted(self._rooms.keys()):
            state = self._rooms[room_id]
            if state.active_session_id is None:
                continue
            if include_expired or not self.is_session_expired(
                state.active_last_activity_at, now=now
            ):
                result.append(replace(state))
        return result

    def _matches_active_session(
        self,
        room_id: str,
        state: RoomState,
        hermes_session_id: str,
    ) -> bool:
        if not hermes_session_id or state.active_session_id is None:
            return False
        if hermes_session_id == state.active_session_id:
            return True
        return self._active_runtime_ids.get(room_id) == hermes_session_id

    async def resolve_session(
        self,
        hermes: HermesClient,
        room_id: str,
        *,
        device_id: str | None = None,
    ) -> RoomSessionHandle:
        """Resolve the Hermes session for ``room_id``: resume if current, else create fresh.

        When an existing Room conversation has expired (``elapsed >= inactivity_timeout_s``),
        performs a best-effort ``session.detach`` (never deleting chat history or clearing
        Long-term memory) before calling ``session.create`` for a fresh conversation.
        """
        now = self._clock()
        state = self._rooms.get(room_id)

        if state is not None and state.active_session_id is not None:
            if not self.is_session_expired(state.active_last_activity_at, now=now):
                try:
                    snapshot = await hermes.session_resume(state.active_session_id)
                    runtime_sid = _extract_str(snapshot, "session_id") or state.active_session_id
                    stored_sid = (
                        _extract_str(snapshot, "stored_session_id") or state.active_session_id
                    )
                    raw_messages = _extract_snapshot_messages(snapshot)
                    history = to_live_history(
                        raw_messages,
                        max_messages=self._history_max_messages,
                        max_chars=self._history_max_chars,
                    )

                    state.active_session_id = stored_sid
                    state.active_last_activity_at = now
                    if device_id is not None:
                        state.last_device_id = device_id
                    self._active_runtime_ids[room_id] = runtime_sid
                    self._save_state()

                    metadata: dict[str, Any] = {}
                    exec_gen = snapshot.get("execution_generation")
                    if isinstance(exec_gen, int):
                        metadata["execution_generation"] = exec_gen

                    return RoomSessionHandle(
                        room_id=room_id,
                        device_id=device_id or state.last_device_id,
                        hermes_session_id=runtime_sid,
                        stored_session_id=stored_sid,
                        resumed=True,
                        voice_history=history,
                        metadata=metadata,
                    )
                except HermesRpcError as exc:
                    logger.info(
                        "Stored Room conversation %s for room %s could not be resumed (%s); "
                        "starting fresh conversation",
                        state.active_session_id,
                        room_id,
                        exc,
                    )
            else:
                detach_id = self._active_runtime_ids.get(room_id) or state.active_session_id
                try:
                    await hermes.session_detach(detach_id)
                except Exception as exc:
                    logger.debug(
                        "Best-effort session.detach(%s) for expired room %s ignored: %s",
                        detach_id,
                        room_id,
                        exc,
                    )
                self._active_runtime_ids.pop(room_id, None)
                state.active_session_id = None
                state.active_last_activity_at = None
                self._save_state()

        created = await hermes.session_create(
            metadata={
                "room_id": room_id,
                "device_id": device_id,
                "title": f"Room: {room_id}",
            }
        )
        runtime_sid = _extract_str(created, "session_id") or _extract_str(
            created, "stored_session_id"
        )
        if not runtime_sid:
            raise HermesRpcError(f"Hermes session.create returned no session_id: {created!r}")
        stored_sid = _extract_str(created, "stored_session_id") or runtime_sid

        if state is None:
            state = RoomState(
                room_id=room_id,
                active_session_id=stored_sid,
                active_last_activity_at=now,
                last_device_id=device_id,
            )
            self._rooms[room_id] = state
        else:
            state.active_session_id = stored_sid
            state.active_last_activity_at = now
            if device_id is not None:
                state.last_device_id = device_id

        self._active_runtime_ids[room_id] = runtime_sid
        self._save_state()

        metadata = {}
        exec_gen = created.get("execution_generation")
        if isinstance(exec_gen, int):
            metadata["execution_generation"] = exec_gen

        return RoomSessionHandle(
            room_id=room_id,
            device_id=device_id or state.last_device_id,
            hermes_session_id=runtime_sid,
            stored_session_id=stored_sid,
            resumed=False,
            voice_history=[],
            metadata=metadata,
        )

    async def on_activity(
        self,
        room_id: str,
        hermes_session_id: str,
        *,
        device_id: str | None = None,
    ) -> None:
        """Refresh the room's active inactivity timer ONLY for its active Room conversation.

        Never modifies any Background conversation timer.
        """
        state = self._rooms.get(room_id)
        if state is None or not self._matches_active_session(room_id, state, hermes_session_id):
            return

        state.active_last_activity_at = self._clock()
        if device_id is not None:
            state.last_device_id = device_id
        self._save_state()

    async def on_live_connection_ended(
        self,
        room_id: str,
        hermes_session_id: str,
        *,
        reason: str,
        delegation_active: bool = False,
    ) -> None:
        """Record clean last-activity timestamp when a Live voice connection ends.

        Preserves ``active_session_id`` so the next normal wake within the inactivity
        window resumes the Room conversation.
        """
        _ = (reason, delegation_active)
        state = self._rooms.get(room_id)
        if state is None or not self._matches_active_session(room_id, state, hermes_session_id):
            return

        state.active_last_activity_at = self._clock()
        self._save_state()

    def build_room_context(
        self,
        handle: RoomSessionHandle,
        *,
        room_id: str,
        device_id: str | None = None,
    ) -> str:
        """Format concise room & device identity metadata for Hermes ``voice_context``."""
        effective_device = device_id or handle.device_id
        if effective_device:
            header = f"Active Room: {room_id} | Device: {effective_device}"
        else:
            header = f"Active Room: {room_id}"

        if handle.extra_voice_context:
            return f"{header}\n{handle.extra_voice_context}"
        return header

    def _load_state(self) -> None:
        path = self._state_path
        if path is None or not path.exists():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to read room state file %s: %s", path, exc)
            return

        if not isinstance(raw, Mapping):
            logger.warning("Ignoring malformed room state file %s (expected JSON object)", path)
            return

        rooms_raw = raw.get("rooms")
        if not isinstance(rooms_raw, Mapping):
            return

        loaded: dict[str, RoomState] = {}
        for key, entry in rooms_raw.items():
            if not isinstance(entry, Mapping):
                continue
            try:
                room_state = RoomState.from_dict(entry)
            except ValueError as exc:
                logger.warning("Skipping invalid room state entry %r: %s", key, exc)
                continue
            loaded[room_state.room_id] = room_state
        self._rooms = loaded

    def _save_state(self) -> None:
        path = self._state_path
        if path is None:
            return

        payload = {
            "version": _STATE_SCHEMA_VERSION,
            "rooms": {
                room_id: state.to_dict() for room_id, state in sorted(self._rooms.items())
            },
        }
        serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"

        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=str(path.parent),
        )
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
                fh.write(serialized)
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


__all__ = [
    "DEFAULT_LIVE_HISTORY_MAX_CHARS",
    "DEFAULT_LIVE_HISTORY_MAX_MESSAGES",
    "OVERSIZED_TURN_GAP_NOTE",
    "RoomCoordinator",
    "RoomState",
    "to_live_history",
]
