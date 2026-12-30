"""Per-device speaker registry, room assignments, targeted commands, and cloud mic status."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from hermes_voice_bridge.admin.store import BridgeStateStore, PersistedDevice
from hermes_voice_bridge.admin.wake_words import WakeWordLibrary, WakeWordModelInfo
from hermes_voice_bridge.coordinator.session import RoomTransportSink
from hermes_voice_bridge.voice.audio import PcmStreamResampler

logger = logging.getLogger(__name__)

DeviceState = Literal["idle", "listening", "thinking", "speaking", "offline"]
CloudMicState = Literal["not_sending", "sending", "unknown"]
CaptureMode = Literal["idle", "local_buffering", "local_bridge_only", "cloud_streaming", "unknown"]

CLOUD_MIC_LABELS: dict[CloudMicState, str] = {
    "not_sending": "Not sending mic audio to cloud",
    "sending": "Sending mic audio to cloud",
    "unknown": "Cloud mic status unknown",
}

STATE_DESCRIPTIONS: dict[DeviceState, str] = {
    "idle": "Waiting for local wake word",
    "listening": "Hearing a request",
    "thinking": "Hermes is working",
    "speaking": "Playing a reply",
    "offline": "Device unreachable",
}

DEFAULT_DEVICE_VOLUME = 70
DEFAULT_WAKE_SENSITIVITY = 0.5
DEFAULT_WAKE_WORD_ID = "hey_hermes"
DEFAULT_TELEMETRY_STALE_S = 15.0
LOCAL_CAPTURE_SAMPLE_RATE = 16000
MAX_LOCAL_CAPTURE_BYTES = LOCAL_CAPTURE_SAMPLE_RATE * 2 * 10  # 10s mono PCM16 cap in RAM


@dataclass
class _LocalCaptureSession:
    """Bounded in-RAM local-only capture from a speaker (never forwarded to cloud)."""

    device_id: str
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    buffer: bytearray = field(default_factory=bytearray)
    resampler: PcmStreamResampler | None = None
    in_rate: int = LOCAL_CAPTURE_SAMPLE_RATE

AdminEventListener = Callable[[dict[str, Any]], Awaitable[None] | None]


def normalize_room_state(raw_state: str) -> DeviceState:
    """Map internal coordinator states onto the five admin UI device states."""
    if raw_state == "connecting":
        # While pre-connecting and buffering locally, the speaker is hearing the user's request,
        # while cloud mic status remains separately reported as "Not sending mic audio to cloud".
        return "listening"
    if raw_state in ("idle", "listening", "thinking", "speaking", "offline"):
        return raw_state  # type: ignore[return-value]
    return "idle"


@dataclass
class DeviceRecord:
    """Authoritative runtime state for a paired or discovered speaker device."""

    device_id: str
    display_name: str
    room_id: str | None = None
    paired: bool = True
    connected: bool = False
    state: DeviceState = "offline"
    capture_mode: CaptureMode = "idle"
    bridge_sending_to_cloud: bool = False
    volume: int = DEFAULT_DEVICE_VOLUME
    wake_sensitivity: float = DEFAULT_WAKE_SENSITIVITY
    wake_word_id: str = DEFAULT_WAKE_WORD_ID
    available_wake_words: list[dict[str, str]] = field(default_factory=list)
    wake_test_active: bool = False
    muted: bool = False
    last_report_at: float | None = None
    last_cloud_audio_at: float | None = None
    last_test_audio_at: float | None = None
    sink: RoomTransportSink | None = field(default=None, repr=False)
    command_seq: int = 0
    pending_sync_commands: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)

    def compute_cloud_mic_state(
        self,
        *,
        now: float,
        stale_after_s: float,
    ) -> CloudMicState:
        """Compute cloud mic transmission status independently from speaker state.

        Rules:
        - Missing or stale telemetry reports ALWAYS yield ``"unknown"``
          (``"Cloud mic status unknown"``) until fresh data arrives.
        - Returns ``"sending"`` (``"Sending mic audio to cloud"``) ONLY when the bridge is
          actively forwarding live microphone audio to GPT-Live AND cloud audio evidence is fresh.
        - Returns ``"not_sending"`` (``"Not sending mic audio to cloud"``) otherwise (including
          while ``listening`` with local buffering or bridge-only audio).
        """
        if self.last_report_at is None:
            return "unknown"
        if (now - self.last_report_at) > stale_after_s:
            return "unknown"
        if self.connected and self.bridge_sending_to_cloud:
            if (
                self.last_cloud_audio_at is not None
                and (now - self.last_cloud_audio_at) <= stale_after_s
            ):
                return "sending"
            # Heartbeats or stale audio alone must not keep claiming live cloud audio transmission.
            return "not_sending"
        return "not_sending"

    def to_public_dict(self, *, now: float, stale_after_s: float) -> dict[str, Any]:
        """Serialize sanitized device status for the admin UI (zero secrets/transcripts)."""
        cloud_state = self.compute_cloud_mic_state(now=now, stale_after_s=stale_after_s)
        report_age_s: float | None = (
            round(max(0.0, now - self.last_report_at), 2)
            if self.last_report_at is not None
            else None
        )
        effective_state: DeviceState = self.state if self.connected else "offline"
        return {
            "device_id": self.device_id,
            "display_name": self.display_name,
            "room_id": self.room_id,
            "paired": self.paired,
            "connected": self.connected,
            "state": effective_state,
            "state_description": STATE_DESCRIPTIONS[effective_state],
            "capture_mode": self.capture_mode,
            "cloud_mic_state": cloud_state,
            "cloud_mic_label": CLOUD_MIC_LABELS[cloud_state],
            "volume": self.volume,
            "wake_sensitivity": round(self.wake_sensitivity, 2),
            "wake_word_id": self.wake_word_id,
            "available_wake_words": list(self.available_wake_words),
            "wake_test_active": self.wake_test_active,
            "muted": self.muted,
            "report_age_s": report_age_s,
            "stale_after_s": stale_after_s,
            "telemetry_stale": cloud_state == "unknown",
        }


class DeviceRegistry:
    """Tracks paired and discovered speakers, independent states, and targeted commands."""

    def __init__(
        self,
        *,
        stale_after_s: float = DEFAULT_TELEMETRY_STALE_S,
        clock: Callable[[], float] = time.monotonic,
        state_store: BridgeStateStore | None = None,
        wake_word_library: WakeWordLibrary | None = None,
    ) -> None:
        if stale_after_s <= 0:
            raise ValueError(f"stale_after_s must be positive, got {stale_after_s}")
        self._stale_after_s = float(stale_after_s)
        self._clock = clock
        self._state_store = state_store
        self._wake_word_library = wake_word_library or WakeWordLibrary()
        self._timeouts_provider: Callable[[], dict[str, float]] | None = None
        self._hermes_provider: Callable[[], dict[str, Any]] | None = None
        self._devices: dict[str, DeviceRecord] = {}
        self._listeners: list[AdminEventListener] = []
        self._local_captures: dict[str, _LocalCaptureSession] = {}

    @property
    def wake_word_library(self) -> WakeWordLibrary:
        return self._wake_word_library

    def bind_timeouts_provider(self, provider: Callable[[], dict[str, float]]) -> None:
        """Bind a callback supplying current timeout settings for state persistence."""
        self._timeouts_provider = provider

    def bind_hermes_provider(self, provider: Callable[[], dict[str, Any]]) -> None:
        """Bind a callback supplying non-secret Hermes connection settings for persistence."""
        self._hermes_provider = provider

    def save_hermes_token(self, token: str) -> bool:
        """Persist a write-only Hermes session token to the sibling 0600 secrets file."""
        if self._state_store is None:
            return False
        return self._state_store.save_hermes_token(token)

    def hydrate_devices(self, persisted_devices: dict[str, PersistedDevice]) -> None:
        """Load persisted paired speakers into the registry in offline state on startup."""
        for dev_id, item in persisted_devices.items():
            if not item.paired or dev_id in self._devices:
                continue
            self._devices[dev_id] = DeviceRecord(
                device_id=item.device_id,
                display_name=item.display_name,
                room_id=item.room_id,
                paired=True,
                connected=False,
                state="offline",
                capture_mode="idle",
                bridge_sending_to_cloud=False,
                volume=item.volume,
                wake_sensitivity=item.wake_sensitivity,
                wake_word_id=item.wake_word_id or DEFAULT_WAKE_WORD_ID,
                last_report_at=None,
                sink=None,
            )

    def persist_state(
        self,
        *,
        timeouts: dict[str, float] | None = None,
        hermes: dict[str, Any] | None = None,
    ) -> bool:
        """Persist paired devices, timeouts, and non-secret Hermes settings if configured."""
        if self._state_store is None:
            return False
        effective_timeouts = timeouts
        if effective_timeouts is None and self._timeouts_provider is not None:
            effective_timeouts = self._timeouts_provider()
        effective_hermes = hermes
        if effective_hermes is None and self._hermes_provider is not None:
            effective_hermes = self._hermes_provider()
        devices_payload = {
            dev_id: {
                "display_name": rec.display_name,
                "room_id": rec.room_id,
                "paired": rec.paired,
                "volume": rec.volume,
                "wake_sensitivity": rec.wake_sensitivity,
                "wake_word_id": rec.wake_word_id,
            }
            for dev_id, rec in self._devices.items()
        }
        return self._state_store.save(
            devices=devices_payload,
            timeouts=effective_timeouts,
            hermes=effective_hermes,
        )

    @property
    def stale_after_s(self) -> float:
        return self._stale_after_s

    def set_stale_after_s(self, value: float) -> None:
        if value <= 0:
            raise ValueError(f"stale_after_s must be positive, got {value}")
        self._stale_after_s = float(value)

    def subscribe(self, listener: AdminEventListener) -> Callable[[], None]:
        self._listeners.append(listener)

        def _unsub() -> None:
            try:
                self._listeners.remove(listener)
            except ValueError:
                pass

        return _unsub

    async def _notify(self, event_type: str, device: DeviceRecord | None = None) -> None:
        if not self._listeners:
            return
        now = self._clock()
        payload: dict[str, Any] = {
            "type": event_type,
            "devices": self.list_devices(),
        }
        if device is not None:
            payload["device"] = device.to_public_dict(now=now, stale_after_s=self._stale_after_s)
        for listener in list(self._listeners):
            try:
                result = listener(payload)
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                logger.debug("Admin event listener failed", exc_info=True)

    def get_device(self, device_id: str) -> DeviceRecord | None:
        return self._devices.get(device_id)

    def list_devices(self, *, paired: bool | None = None) -> list[dict[str, Any]]:
        now = self._clock()
        records = sorted(
            self._devices.values(),
            key=lambda d: (
                0 if d.paired else 1,
                (d.room_id or "zzz").lower(),
                d.display_name.lower(),
                d.device_id.lower(),
            ),
        )
        out: list[dict[str, Any]] = []
        for rec in records:
            if paired is not None and rec.paired is not paired:
                continue
            out.append(rec.to_public_dict(now=now, stale_after_s=self._stale_after_s))
        return out

    def find_connected_device_for_room(
        self,
        room_id: str,
        *,
        exclude_sink: RoomTransportSink | None = None,
    ) -> DeviceRecord | None:
        """Return another connected paired device currently assigned to ``room_id`` if any."""
        for rec in self._devices.values():
            if (
                rec.paired
                and rec.connected
                and rec.sink is not None
                and not rec.sink.is_closed
                and rec.room_id == room_id
                and (exclude_sink is None or rec.sink is not exclude_sink)
            ):
                return rec
        return None

    async def register_connection(
        self,
        device_id: str,
        sink: RoomTransportSink,
        *,
        room_id: str | None = None,
        display_name: str | None = None,
        paired: bool = True,
        initial_state: DeviceState = "idle",
        report_telemetry: bool = True,
    ) -> DeviceRecord:
        now = self._clock()
        existing = self._devices.get(device_id)
        if existing is None:
            record = DeviceRecord(
                device_id=device_id,
                display_name=(display_name or device_id).strip() or device_id,
                room_id=room_id,
                paired=paired,
                connected=True,
                state=initial_state,
                capture_mode="idle",
                bridge_sending_to_cloud=False,
                last_report_at=now if report_telemetry else None,
                sink=sink,
            )
            self._devices[device_id] = record
        else:
            existing.sink = sink
            existing.connected = True
            if display_name and existing.display_name == existing.device_id:
                existing.display_name = display_name.strip() or existing.display_name
            # Preserve server-authoritative room assignment on reconnect if already set.
            if room_id is not None and existing.room_id is None:
                existing.room_id = room_id
            if paired:
                existing.paired = True
            existing.state = initial_state
            existing.bridge_sending_to_cloud = False
            if report_telemetry:
                existing.last_report_at = now
            record = existing

            # Replay any settings saved while the speaker was offline.
            if record.pending_sync_commands:
                pending = list(record.pending_sync_commands.items())
                record.pending_sync_commands.clear()
                for cmd_name, cmd_params in pending:
                    delivered = await self._send_device_command(record, cmd_name, cmd_params)
                    if not delivered:
                        record.pending_sync_commands[cmd_name] = cmd_params
            elif record.paired:
                # Sync persisted room/volume/sensitivity to a reconnecting paired hardware speaker.
                if record.room_id:
                    await self._send_device_command(
                        record,
                        "assign_room",
                        {"room_id": record.room_id, "previous_room_id": record.room_id},
                    )
                await self._send_device_command(record, "set_volume", {"volume": record.volume})
                await self._send_device_command(
                    record,
                    "set_wake_sensitivity",
                    {"wake_sensitivity": round(record.wake_sensitivity, 2)},
                )
                model_info = self._wake_word_library.get_model(record.wake_word_id)
                ww_params = (
                    model_info.to_device_command_params()
                    if model_info is not None
                    else {"wake_word_id": record.wake_word_id}
                )
                await self._send_device_command(record, "set_wake_word", ww_params)

        await self._notify("device_updated", record)
        return record

    async def unregister_connection(
        self,
        device_id: str,
        sink: RoomTransportSink | None = None,
    ) -> None:
        record = self._devices.get(device_id)
        if record is None:
            return
        if sink is not None and record.sink is not None and record.sink is not sink:
            return
        record.sink = None
        record.connected = False
        record.state = "offline"
        record.capture_mode = "idle"
        record.bridge_sending_to_cloud = False
        self.finish_local_capture(device_id)
        await self._notify("device_updated", record)

    async def announce_discovered(
        self,
        device_id: str,
        *,
        display_name: str | None = None,
        room_id: str | None = None,
        sink: RoomTransportSink | None = None,
        report_telemetry: bool = True,
    ) -> DeviceRecord:
        """Register an unpaired speaker discovered on the local network (or simulated)."""
        now = self._clock()
        cleaned_id = device_id.strip()
        if not cleaned_id:
            raise ValueError("device_id must be non-empty")
        existing = self._devices.get(cleaned_id)
        if existing is None:
            record = DeviceRecord(
                device_id=cleaned_id,
                display_name=(display_name or cleaned_id).strip() or cleaned_id,
                room_id=room_id,
                paired=False,
                connected=sink is not None,
                state="idle" if sink is not None else "offline",
                capture_mode="idle",
                bridge_sending_to_cloud=False,
                last_report_at=now if report_telemetry else None,
                sink=sink,
            )
            self._devices[cleaned_id] = record
        else:
            if display_name:
                existing.display_name = display_name.strip() or existing.display_name
            if sink is not None:
                existing.sink = sink
                existing.connected = True
                if existing.state == "offline":
                    existing.state = "idle"
            if report_telemetry:
                existing.last_report_at = now
            record = existing

        await self._notify("device_updated", record)
        return record

    async def update_device_state(
        self,
        device_id: str,
        state: str,
        *,
        room_id: str | None = None,
        capture_mode: CaptureMode | None = None,
        bridge_sending_to_cloud: bool | None = None,
        refresh_report: bool = True,
    ) -> DeviceRecord | None:
        """Update live state for a single device without affecting any other speaker."""
        record = self._devices.get(device_id)
        if record is None:
            return None
        now = self._clock()
        normalized = normalize_room_state(state)
        record.state = normalized
        if normalized == "offline":
            record.connected = False
            record.bridge_sending_to_cloud = False
            record.capture_mode = "idle"
        if room_id is not None:
            record.room_id = room_id
        if capture_mode is not None:
            record.capture_mode = capture_mode
        if bridge_sending_to_cloud is not None:
            record.bridge_sending_to_cloud = bridge_sending_to_cloud
            if bridge_sending_to_cloud:
                record.last_cloud_audio_at = now
                record.capture_mode = "cloud_streaming"
        if refresh_report:
            record.last_report_at = now

        await self._notify("device_updated", record)
        return record

    async def record_device_telemetry(
        self,
        device_id: str,
        *,
        state: str | None = None,
        capture_mode: str | None = None,
        volume: int | None = None,
        wake_sensitivity: float | None = None,
        wake_word_id: str | None = None,
        available_wake_words: list[dict[str, str]] | None = None,
        muted: bool | None = None,
        missing_report: bool = False,
    ) -> DeviceRecord | None:
        """Apply an inbound telemetry frame reported by a speaker.

        Note: speaker telemetry NEVER sets ``bridge_sending_to_cloud = True``. Only the bridge
        itself sets ``bridge_sending_to_cloud = True`` when it actually transmits audio to
        GPT-Live.
        """
        record = self._devices.get(device_id)
        if record is None:
            return None

        if missing_report:
            record.last_report_at = None
            await self._notify("device_updated", record)
            return record

        now = self._clock()
        record.last_report_at = now

        if isinstance(state, str) and state in ("idle", "listening", "thinking", "speaking"):
            record.state = state  # type: ignore[assignment]
        if isinstance(capture_mode, str) and capture_mode in (
            "idle",
            "local_buffering",
            "local_bridge_only",
            "unknown",
        ):
            record.capture_mode = capture_mode  # type: ignore[assignment]
            if capture_mode in ("idle", "local_buffering", "local_bridge_only"):
                # Speaker-reported local capture cannot claim cloud transmission.
                if not record.bridge_sending_to_cloud:
                    record.bridge_sending_to_cloud = False
        if isinstance(volume, int) and not isinstance(volume, bool) and 0 <= volume <= 100:
            record.volume = volume
        if (
            isinstance(wake_sensitivity, (int, float))
            and not isinstance(wake_sensitivity, bool)
            and math.isfinite(float(wake_sensitivity))
            and 0.0 <= float(wake_sensitivity) <= 1.0
        ):
            record.wake_sensitivity = round(float(wake_sensitivity), 2)
        if isinstance(wake_word_id, str) and wake_word_id.strip():
            record.wake_word_id = wake_word_id.strip()
        if isinstance(available_wake_words, list):
            cleaned_models: list[dict[str, str]] = []
            for item in available_wake_words:
                if isinstance(item, dict):
                    mid = str(item.get("id") or "").strip()
                    label = str(item.get("wake_word") or mid).strip()
                    if mid:
                        cleaned_models.append({"id": mid, "wake_word": label})
            if cleaned_models:
                record.available_wake_words = cleaned_models
        if isinstance(muted, bool):
            record.muted = muted
            if muted and not record.bridge_sending_to_cloud:
                record.capture_mode = "idle"

        await self._notify("device_updated", record)
        return record

    def mark_cloud_audio_sent(self, device_id: str) -> bool:
        """Mark that the bridge has actually transmitted live mic audio to GPT-Live.

        Returns True iff ``bridge_sending_to_cloud`` transitioned from False -> True.
        """
        record = self._devices.get(device_id)
        if record is None:
            return False
        now = self._clock()
        changed = not record.bridge_sending_to_cloud or record.last_report_at is None
        record.bridge_sending_to_cloud = True
        record.capture_mode = "cloud_streaming"
        record.last_report_at = now
        record.last_cloud_audio_at = now
        return changed

    def mark_cloud_audio_stopped(self, device_id: str) -> bool:
        """Mark that the bridge is no longer forwarding mic audio to GPT-Live."""
        record = self._devices.get(device_id)
        if record is None:
            return False
        changed = record.bridge_sending_to_cloud
        record.bridge_sending_to_cloud = False
        if record.capture_mode == "cloud_streaming":
            record.capture_mode = "idle"
        if record.connected:
            record.last_report_at = self._clock()
        return changed

    def mark_telemetry_missing(self, device_id: str) -> bool:
        """Clear last_report_at so cloud mic status reports ``unknown`` until fresh data arrives."""
        record = self._devices.get(device_id)
        if record is None:
            return False
        record.last_report_at = None
        return True

    async def notify_device_updated(self, device_id: str) -> None:
        """Broadcast the latest sanitized state for ``device_id`` to admin listeners."""
        record = self._devices.get(device_id)
        if record is not None:
            await self._notify("device_updated", record)

    async def notify_event(self, event_type: str, payload: dict[str, Any] | None = None) -> None:
        """Broadcast a sanitized non-device admin event (e.g. timeout settings update)."""
        if not self._listeners:
            return
        message: dict[str, Any] = {"type": event_type}
        if payload:
            message.update(payload)
        for listener in list(self._listeners):
            try:
                result = listener(message)
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                logger.debug("Admin event listener failed", exc_info=True)

    async def pair_device(
        self,
        device_id: str,
        *,
        room_id: str | None = None,
        display_name: str | None = None,
    ) -> tuple[DeviceRecord, bool]:
        record = self._devices.get(device_id)
        if record is None:
            raise KeyError(f"Unknown device: {device_id}")
        record.paired = True
        if display_name and display_name.strip():
            record.display_name = display_name.strip()
        if room_id is not None:
            cleaned_room = room_id.strip()
            record.room_id = cleaned_room or None
        delivered = await self._send_device_command(
            record,
            "pair",
            {
                "paired": True,
                "room_id": record.room_id,
                "display_name": record.display_name,
            },
        )
        self.persist_state()
        await self._notify("device_updated", record)
        return record, delivered

    async def assign_room(
        self,
        device_id: str,
        new_room_id: str,
    ) -> tuple[DeviceRecord, str | None, bool]:
        """Reassign ONLY ``device_id`` to ``new_room_id`` and return ``(record, old_room_id, delivered)``."""
        record = self._devices.get(device_id)
        if record is None:
            raise KeyError(f"Unknown device: {device_id}")
        cleaned_room = new_room_id.strip()
        if not cleaned_room:
            raise ValueError("room_id must be non-empty")
        old_room_id = record.room_id
        record.room_id = cleaned_room
        params = {"room_id": cleaned_room, "previous_room_id": old_room_id}
        delivered = await self._send_device_command(record, "assign_room", params)
        if delivered:
            record.pending_sync_commands.pop("assign_room", None)
        else:
            record.pending_sync_commands["assign_room"] = params
        self.persist_state()
        await self._notify("device_updated", record)
        return record, old_room_id, delivered

    async def set_volume(self, device_id: str, volume: int) -> tuple[DeviceRecord, bool]:
        record = self._devices.get(device_id)
        if record is None:
            raise KeyError(f"Unknown device: {device_id}")
        if isinstance(volume, bool) or not isinstance(volume, int) or not (0 <= volume <= 100):
            raise ValueError("volume must be an integer between 0 and 100")
        record.volume = volume
        params = {"volume": volume}
        delivered = await self._send_device_command(record, "set_volume", params)
        if delivered:
            record.pending_sync_commands.pop("set_volume", None)
        else:
            record.pending_sync_commands["set_volume"] = params
        self.persist_state()
        await self._notify("device_updated", record)
        return record, delivered

    async def identify_device(self, device_id: str) -> tuple[DeviceRecord, bool]:
        """Trigger an audible chime + LED flash on ONLY ``device_id``."""
        record = self._devices.get(device_id)
        if record is None:
            raise KeyError(f"Unknown device: {device_id}")
        if not record.connected or record.sink is None or record.sink.is_closed:
            return record, False
        delivered = await self._send_device_command(record, "identify", {})
        return record, delivered

    async def set_wake_word(
        self,
        device_id: str,
        wake_word_id: str,
        *,
        model_info: WakeWordModelInfo | None = None,
    ) -> tuple[DeviceRecord, bool]:
        """Switch ONLY ``device_id`` to ``wake_word_id`` (built-in or bridge-hosted custom model)."""
        record = self._devices.get(device_id)
        if record is None:
            raise KeyError(f"Unknown device: {device_id}")
        cleaned = wake_word_id.strip()
        if not cleaned:
            raise ValueError("wake_word_id must be non-empty")
        resolved = model_info or self._wake_word_library.get_model(cleaned)
        if resolved is None:
            raise ValueError(f"Unknown wake word model: {cleaned!r}")
        record.wake_word_id = resolved.model_id
        params = resolved.to_device_command_params()
        delivered = await self._send_device_command(record, "set_wake_word", params)
        if delivered:
            record.pending_sync_commands.pop("set_wake_word", None)
        else:
            record.pending_sync_commands["set_wake_word"] = params
        self.persist_state()
        await self._notify("device_updated", record)
        return record, delivered

    async def set_wake_test_mode(self, device_id: str, active: bool) -> tuple[DeviceRecord, bool]:
        """Enable/disable onboarding wake-word verification mode on ``device_id``."""
        record = self._devices.get(device_id)
        if record is None:
            raise KeyError(f"Unknown device: {device_id}")
        record.wake_test_active = bool(active)
        delivered = await self._send_device_command(
            record, "wake_test", {"active": bool(active)}
        )
        await self._notify("device_updated", record)
        return record, delivered

    async def record_wake_test_detected(
        self,
        device_id: str,
        *,
        wake_word: str = "",
        wake_word_id: str = "",
    ) -> DeviceRecord | None:
        """Broadcast live onboarding wake-word verification without opening a cloud voice call."""
        record = self._devices.get(device_id)
        if record is None:
            return None
        record.wake_test_active = False
        record.last_report_at = self._clock()
        await self.notify_event(
            "wake_test_detected",
            {
                "device_id": device_id,
                "wake_word": wake_word or record.wake_word_id,
                "wake_word_id": wake_word_id or record.wake_word_id,
            },
        )
        await self._notify("device_updated", record)
        return record

    async def play_test_audio(self, device_id: str) -> tuple[DeviceRecord, bool]:
        record = self._devices.get(device_id)
        if record is None:
            raise KeyError(f"Unknown device: {device_id}")
        if not record.connected or record.sink is None or record.sink.is_closed:
            return record, False
        now = self._clock()
        delivered = await self._send_device_command(record, "play_test_audio", {"tone": "chime"})
        if delivered:
            record.last_test_audio_at = now
        await self._notify("device_updated", record)
        return record, delivered

    async def set_wake_sensitivity(
        self, device_id: str, sensitivity: float
    ) -> tuple[DeviceRecord, bool]:
        record = self._devices.get(device_id)
        if record is None:
            raise KeyError(f"Unknown device: {device_id}")
        if (
            isinstance(sensitivity, bool)
            or not isinstance(sensitivity, (int, float))
            or not math.isfinite(float(sensitivity))
            or not (0.0 <= float(sensitivity) <= 1.0)
        ):
            raise ValueError("wake_sensitivity must be a number between 0.0 and 1.0")
        rounded = round(float(sensitivity), 2)
        record.wake_sensitivity = rounded
        params = {"wake_sensitivity": rounded}
        delivered = await self._send_device_command(record, "set_wake_sensitivity", params)
        if delivered:
            record.pending_sync_commands.pop("set_wake_sensitivity", None)
        else:
            record.pending_sync_commands["set_wake_sensitivity"] = params
        self.persist_state()
        await self._notify("device_updated", record)
        return record, delivered

    async def start_local_capture(
        self,
        device_id: str,
        *,
        duration_ms: int = 3500,
    ) -> tuple[bytes, int]:
        """Capture a short 16 kHz mono PCM16 clip locally from ``device_id`` (zero cloud audio).

        Audio is buffered exclusively in RAM for the duration of the enrollment/test clip
        and discarded immediately after returning.
        """
        record = self._devices.get(device_id)
        if record is None:
            raise KeyError(f"Unknown device: {device_id}")
        if not record.connected or record.sink is None or record.sink.is_closed:
            raise RuntimeError("Speaker is offline and cannot record a voice sample.")
        if device_id in self._local_captures:
            raise RuntimeError("Speaker is already recording a local voice sample.")

        clamped_ms = max(1000, min(8000, int(duration_ms)))
        session = _LocalCaptureSession(device_id=device_id)
        self._local_captures[device_id] = session
        try:
            delivered = await self._send_device_command(
                record,
                "local_capture",
                {"active": True, "duration_ms": clamped_ms},
            )
            if not delivered:
                raise RuntimeError("Failed to send local capture command to speaker.")
            try:
                await asyncio.wait_for(
                    session.done_event.wait(),
                    timeout=(clamped_ms / 1000.0) + 4.0,
                )
            except TimeoutError:
                pass
            return bytes(session.buffer), LOCAL_CAPTURE_SAMPLE_RATE
        finally:
            self._local_captures.pop(device_id, None)
            session.buffer.clear()
            if record.connected and record.sink is not None and not record.sink.is_closed:
                await self._send_device_command(record, "local_capture", {"active": False})

    def feed_local_capture_audio(
        self,
        device_id: str,
        pcm_bytes: bytes,
        *,
        in_rate: int = LOCAL_CAPTURE_SAMPLE_RATE,
    ) -> bool:
        """Intercept inbound speaker PCM16 during local enrollment/test so it never hits cloud."""
        session = self._local_captures.get(device_id)
        if session is None:
            return False
        if not pcm_bytes:
            return True
        if in_rate != LOCAL_CAPTURE_SAMPLE_RATE:
            if session.resampler is None or session.in_rate != in_rate:
                session.in_rate = in_rate
                session.resampler = PcmStreamResampler(in_rate, LOCAL_CAPTURE_SAMPLE_RATE)
            chunk = session.resampler.resample(pcm_bytes)
        else:
            chunk = pcm_bytes
        remaining = MAX_LOCAL_CAPTURE_BYTES - len(session.buffer)
        if remaining > 0 and chunk:
            session.buffer.extend(chunk[:remaining])
        if len(session.buffer) >= MAX_LOCAL_CAPTURE_BYTES:
            session.done_event.set()
        return True

    def finish_local_capture(self, device_id: str) -> None:
        """Mark an active local-only capture session complete."""
        session = self._local_captures.get(device_id)
        if session is not None:
            session.done_event.set()

    async def _send_device_command(
        self,
        record: DeviceRecord,
        command: str,
        params: dict[str, Any],
    ) -> bool:
        """Send a targeted command JSON frame ONLY to ``record.sink``."""
        sink = record.sink
        if sink is None or sink.is_closed:
            return False
        record.command_seq += 1
        payload: dict[str, Any] = {
            "type": "admin_command",
            "command": command,
            "device_id": record.device_id,
            "seq": record.command_seq,
            **params,
        }
        try:
            await sink.send_json(payload)
            return True
        except Exception:
            logger.debug("Failed to deliver admin command %s to %s", command, record.device_id)
            return False
