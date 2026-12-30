"""Atomic JSON persistence for non-sensitive bridge device & timeout configuration.

Explicitly stores ONLY operational speaker metadata (device_id, display_name, room_id,
paired, volume, wake_sensitivity) and the two timeout settings. Never stores credentials,
audio, transcripts, conversation history, or approvals.
"""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

STATE_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class PersistedDevice:
    """Sanitized persisted speaker settings."""

    device_id: str
    display_name: str
    room_id: str | None
    paired: bool
    volume: int
    wake_sensitivity: float
    wake_word_id: str | None = None


@dataclass(frozen=True, slots=True)
class PersistedHermesConfig:
    """Non-sensitive Hermes gateway connection settings stored in ``state.json``."""

    hermes_base_url: str | None = None
    hermes_profile: str | None = None
    inject_developer_persona: bool | None = None
    developer_persona: str | None = None


@dataclass(frozen=True, slots=True)
class PersistedState:
    """Loaded operational bridge state."""

    devices: dict[str, PersistedDevice]
    silence_timeout_s: float | None = None
    room_inactivity_timeout_s: float | None = None
    hermes: PersistedHermesConfig | None = None


class BridgeStateStore:
    """Atomic JSON file store for paired speakers and independent timeout settings."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    @property
    def secrets_path(self) -> Path:
        return self._path.with_name("hermes-secrets.json")

    def load_hermes_token(self) -> str | None:
        """Load persisted write-only Hermes session token from sibling 0600 secrets file."""
        if not self.secrets_path.is_file():
            return None
        try:
            raw = json.loads(self.secrets_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to read Hermes secrets from %s: %s", self.secrets_path, exc)
            return None
        if not isinstance(raw, dict):
            return None
        tok = raw.get("hermes_session_token")
        if isinstance(tok, str) and tok.strip():
            return tok.strip()
        return None

    def save_hermes_token(self, token: str) -> bool:
        """Atomically persist write-only Hermes session token with 0600 permissions."""
        cleaned = token.strip()
        payload = {"version": STATE_SCHEMA_VERSION, "hermes_session_token": cleaned}
        serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        tmp_path: str | None = None
        try:
            self.secrets_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(
                prefix=f".{self.secrets_path.name}.",
                suffix=".tmp",
                dir=str(self.secrets_path.parent),
            )
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(serialized)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.secrets_path)
            tmp_path = None
            return True
        except Exception as exc:
            logger.warning("Failed to persist Hermes secrets to %s: %s", self.secrets_path, exc)
            return False
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def load(self) -> PersistedState:
        """Load persisted devices and timeouts, returning empty state if absent or invalid."""
        if not self._path.is_file():
            return PersistedState(devices={})

        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to read bridge state from %s: %s", self._path, exc)
            return PersistedState(devices={})

        if not isinstance(raw, dict):
            return PersistedState(devices={})

        devices: dict[str, PersistedDevice] = {}
        raw_devices = raw.get("devices")
        if isinstance(raw_devices, dict):
            for dev_id, item in raw_devices.items():
                if not isinstance(dev_id, str) or not dev_id.strip() or not isinstance(item, dict):
                    continue
                cleaned_id = dev_id.strip()
                display_name = item.get("display_name")
                if not isinstance(display_name, str) or not display_name.strip():
                    display_name = cleaned_id
                room_id = item.get("room_id")
                cleaned_room = (
                    room_id.strip()
                    if isinstance(room_id, str) and room_id.strip()
                    else None
                )
                paired = bool(item.get("paired", False))
                raw_vol = item.get("volume", 70)
                volume = (
                    raw_vol
                    if isinstance(raw_vol, int) and not isinstance(raw_vol, bool) and 0 <= raw_vol <= 100
                    else 70
                )
                raw_sens = item.get("wake_sensitivity", 0.5)
                if (
                    isinstance(raw_sens, (int, float))
                    and not isinstance(raw_sens, bool)
                    and math.isfinite(float(raw_sens))
                    and 0.0 <= float(raw_sens) <= 1.0
                ):
                    wake_sensitivity = round(float(raw_sens), 2)
                else:
                    wake_sensitivity = 0.5

                raw_ww = item.get("wake_word_id")
                wake_word_id = (
                    raw_ww.strip() if isinstance(raw_ww, str) and raw_ww.strip() else None
                )

                devices[cleaned_id] = PersistedDevice(
                    device_id=cleaned_id,
                    display_name=display_name.strip(),
                    room_id=cleaned_room,
                    paired=paired,
                    volume=volume,
                    wake_sensitivity=wake_sensitivity,
                    wake_word_id=wake_word_id,
                )

        silence_timeout_s: float | None = None
        room_inactivity_timeout_s: float | None = None
        raw_timeouts = raw.get("timeouts")
        if isinstance(raw_timeouts, dict):
            sil = raw_timeouts.get("silence_timeout_s")
            if (
                isinstance(sil, (int, float))
                and not isinstance(sil, bool)
                and math.isfinite(float(sil))
                and float(sil) > 0
            ):
                silence_timeout_s = float(sil)
            inact = raw_timeouts.get("room_inactivity_timeout_s")
            if (
                isinstance(inact, (int, float))
                and not isinstance(inact, bool)
                and math.isfinite(float(inact))
                and float(inact) > 0
            ):
                room_inactivity_timeout_s = float(inact)

        hermes_cfg: PersistedHermesConfig | None = None
        raw_hermes = raw.get("hermes")
        if isinstance(raw_hermes, dict):
            raw_url = raw_hermes.get("hermes_base_url")
            url_val = (
                raw_url.strip().rstrip("/")
                if isinstance(raw_url, str)
                and raw_url.strip().startswith(("http://", "https://"))
                else None
            )
            raw_prof = raw_hermes.get("hermes_profile")
            prof_val = (
                raw_prof.strip()
                if isinstance(raw_prof, str) and raw_prof.strip()
                else None
            )
            raw_persona = raw_hermes.get("inject_developer_persona")
            persona_val = raw_persona if isinstance(raw_persona, bool) else None
            raw_persona_text = raw_hermes.get("developer_persona")
            persona_text_val = (
                raw_persona_text.strip()
                if isinstance(raw_persona_text, str) and raw_persona_text.strip()
                else None
            )
            if (
                url_val is not None
                or prof_val is not None
                or persona_val is not None
                or persona_text_val is not None
            ):
                hermes_cfg = PersistedHermesConfig(
                    hermes_base_url=url_val,
                    hermes_profile=prof_val,
                    inject_developer_persona=persona_val,
                    developer_persona=persona_text_val,
                )

        return PersistedState(
            devices=devices,
            silence_timeout_s=silence_timeout_s,
            room_inactivity_timeout_s=room_inactivity_timeout_s,
            hermes=hermes_cfg,
        )

    def save(
        self,
        *,
        devices: dict[str, dict[str, Any]],
        timeouts: dict[str, float] | None = None,
        hermes: dict[str, Any] | None = None,
    ) -> bool:
        """Atomically persist paired device config, timeouts, and non-secret Hermes settings."""
        sanitized_devices: dict[str, dict[str, Any]] = {}
        for dev_id, item in sorted(devices.items()):
            if not item.get("paired", False):
                continue
            sanitized_devices[dev_id] = {
                "display_name": str(item.get("display_name") or dev_id),
                "room_id": item.get("room_id"),
                "paired": True,
                "volume": int(item.get("volume", 70)),
                "wake_sensitivity": round(float(item.get("wake_sensitivity", 0.5)), 2),
                "wake_word_id": item.get("wake_word_id") or None,
            }

        payload: dict[str, Any] = {
            "version": STATE_SCHEMA_VERSION,
            "devices": sanitized_devices,
        }
        if timeouts is not None:
            payload["timeouts"] = {
                "silence_timeout_s": float(timeouts["silence_timeout_s"]),
                "room_inactivity_timeout_s": float(timeouts["room_inactivity_timeout_s"]),
            }
        if hermes is not None:
            saved_persona = (
                hermes.get("developer_persona")
                if hermes.get("developer_persona_is_custom")
                else None
            )
            payload["hermes"] = {
                "hermes_base_url": str(hermes.get("hermes_base_url") or ""),
                "hermes_profile": hermes.get("hermes_profile") or None,
                "inject_developer_persona": bool(hermes.get("inject_developer_persona", True)),
                "developer_persona": saved_persona or None,
            }

        serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        tmp_path: str | None = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(
                prefix=f".{self._path.name}.",
                suffix=".tmp",
                dir=str(self._path.parent),
            )
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(serialized)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self._path)
            tmp_path = None
            return True
        except Exception as exc:
            logger.warning("Failed to persist bridge state to %s: %s", self._path, exc)
            return False
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
