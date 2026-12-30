"""Environment-driven configuration for Hermes Voice Bridge."""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})

DEFAULT_HERMES_BASE_URL = "http://127.0.0.1:8080"
DEFAULT_BRIDGE_HOST = "127.0.0.1"
DEFAULT_BRIDGE_PORT = 8765
DEFAULT_SILENCE_TIMEOUT_S = 15.0
DEFAULT_ROOM_INACTIVITY_TIMEOUT_S = 1800.0
DEFAULT_INJECT_DEVELOPER_PERSONA = True
DEFAULT_VOICE_CONTEXT_MAX_CHARS = 6000
MAX_DEVELOPER_PERSONA_CHARS = 4000
DEFAULT_ADMIN_TELEMETRY_STALE_S = 15.0


def _parse_bool(raw: str, *, env_name: str) -> bool:
    normalized = raw.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise ValueError(f"Invalid boolean value for {env_name}: {raw!r}")


def _parse_int(raw: str, *, env_name: str) -> int:
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid integer value for {env_name}: {raw!r}") from exc


def _parse_float(raw: str, *, env_name: str) -> float:
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid numeric value for {env_name}: {raw!r}") from exc


@dataclass(frozen=True, slots=True)
class BridgeConfig:
    """Configuration for the headless voice bridge."""

    hermes_base_url: str = DEFAULT_HERMES_BASE_URL
    hermes_session_token: str = field(default="", repr=False)
    hermes_profile: str | None = None
    bridge_host: str = DEFAULT_BRIDGE_HOST
    bridge_port: int = DEFAULT_BRIDGE_PORT
    silence_timeout_s: float = DEFAULT_SILENCE_TIMEOUT_S
    room_inactivity_timeout_s: float = DEFAULT_ROOM_INACTIVITY_TIMEOUT_S
    inject_developer_persona: bool = DEFAULT_INJECT_DEVELOPER_PERSONA
    developer_persona: str | None = None
    voice_context_max_chars: int = DEFAULT_VOICE_CONTEXT_MAX_CHARS
    admin_token: str = field(default="", repr=False)
    admin_telemetry_stale_s: float = DEFAULT_ADMIN_TELEMETRY_STALE_S
    bridge_state_path: str | None = None

    def __post_init__(self) -> None:
        normalized_url = self.hermes_base_url.strip().rstrip("/")
        if not normalized_url or not (
            normalized_url.startswith("http://") or normalized_url.startswith("https://")
        ):
            raise ValueError(
                f"HERMES_BASE_URL must start with http:// or https://, got {self.hermes_base_url!r}"
            )
        object.__setattr__(self, "hermes_base_url", normalized_url)

        profile = self.hermes_profile.strip() if self.hermes_profile else None
        object.__setattr__(self, "hermes_profile", profile or None)

        persona = self.developer_persona.strip() if isinstance(self.developer_persona, str) else None
        if persona and len(persona) > MAX_DEVELOPER_PERSONA_CHARS:
            raise ValueError(
                f"developer_persona must be at most {MAX_DEVELOPER_PERSONA_CHARS} characters"
            )
        object.__setattr__(self, "developer_persona", persona or None)

        if not (1 <= self.bridge_port <= 65535):
            raise ValueError(f"BRIDGE_PORT must be between 1 and 65535, got {self.bridge_port}")
        if not math.isfinite(self.silence_timeout_s) or self.silence_timeout_s <= 0:
            raise ValueError(
                f"SILENCE_TIMEOUT_S must be positive, got {self.silence_timeout_s}"
            )
        if not math.isfinite(self.room_inactivity_timeout_s) or self.room_inactivity_timeout_s <= 0:
            raise ValueError(
                f"ROOM_INACTIVITY_TIMEOUT_S must be positive, got {self.room_inactivity_timeout_s}"
            )
        if self.voice_context_max_chars <= 0:
            raise ValueError(
                f"VOICE_CONTEXT_MAX_CHARS must be positive, got {self.voice_context_max_chars}"
            )
        if not math.isfinite(self.admin_telemetry_stale_s) or self.admin_telemetry_stale_s <= 0:
            raise ValueError(
                f"ADMIN_TELEMETRY_STALE_S must be positive, got {self.admin_telemetry_stale_s}"
            )
        object.__setattr__(self, "admin_token", self.admin_token.strip())
        state_path = self.bridge_state_path.strip() if self.bridge_state_path else None
        object.__setattr__(self, "bridge_state_path", state_path or None)

    @property
    def hermes_ws_base_url(self) -> str:
        """Return the WebSocket base URL derived from ``hermes_base_url``."""
        if self.hermes_base_url.startswith("https://"):
            return "wss://" + self.hermes_base_url[len("https://") :]
        return "ws://" + self.hermes_base_url[len("http://") :]

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> BridgeConfig:
        """Build a ``BridgeConfig`` from environment variables."""
        source = os.environ if env is None else env
        return cls(
            hermes_base_url=source.get("HERMES_BASE_URL", DEFAULT_HERMES_BASE_URL),
            hermes_session_token=source.get("HERMES_SESSION_TOKEN", ""),
            hermes_profile=source.get("HERMES_PROFILE") or None,
            bridge_host=source.get("BRIDGE_HOST", DEFAULT_BRIDGE_HOST),
            bridge_port=_parse_int(
                source.get("BRIDGE_PORT", str(DEFAULT_BRIDGE_PORT)),
                env_name="BRIDGE_PORT",
            ),
            silence_timeout_s=_parse_float(
                source.get("SILENCE_TIMEOUT_S", str(DEFAULT_SILENCE_TIMEOUT_S)),
                env_name="SILENCE_TIMEOUT_S",
            ),
            room_inactivity_timeout_s=_parse_float(
                source.get(
                    "ROOM_INACTIVITY_TIMEOUT_S",
                    str(DEFAULT_ROOM_INACTIVITY_TIMEOUT_S),
                ),
                env_name="ROOM_INACTIVITY_TIMEOUT_S",
            ),
            inject_developer_persona=_parse_bool(
                source.get(
                    "INJECT_DEVELOPER_PERSONA",
                    "true" if DEFAULT_INJECT_DEVELOPER_PERSONA else "false",
                ),
                env_name="INJECT_DEVELOPER_PERSONA",
            ),
            voice_context_max_chars=_parse_int(
                source.get("VOICE_CONTEXT_MAX_CHARS", str(DEFAULT_VOICE_CONTEXT_MAX_CHARS)),
                env_name="VOICE_CONTEXT_MAX_CHARS",
            ),
            admin_token=source.get("ADMIN_TOKEN", ""),
            admin_telemetry_stale_s=_parse_float(
                source.get("ADMIN_TELEMETRY_STALE_S", str(DEFAULT_ADMIN_TELEMETRY_STALE_S)),
                env_name="ADMIN_TELEMETRY_STALE_S",
            ),
            bridge_state_path=source.get("BRIDGE_STATE_PATH") or None,
        )
