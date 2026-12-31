"""Independent, credential-safe bridge diagnostics for Hermes Gateway and GPT-Live."""

from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from hermes_voice_bridge.config import BridgeConfig
from hermes_voice_bridge.errors import (
    HermesRpcError,
    SubscriptionAuthError,
    VoiceConnectionError,
    sanitize_sensitive_text,
)
from hermes_voice_bridge.hermes.client import HermesClient
from hermes_voice_bridge.hermes.models import voices_for_gpt_live_status
from hermes_voice_bridge.voice.engine import VoiceEngine

HermesProbe = Callable[[], Awaitable[bool]]

_GENERIC_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{4,}")
_GENERIC_SECRET_PARAM_RE = re.compile(
    r"(?i)\b(token|secret|api[_-]?key|password|authorization)\s*=\s*[^\s&;,\"']+"
)
_GENERIC_JSON_SECRET_RE = re.compile(
    r'(?i)("(?:api[_-]?key|token|secret|password|authorization|access[_-]?token|refresh[_-]?token)"\s*:\s*")([^"]+)(")'
)


class AdminDiagnosticsService:
    """Runs independent health checks for Hermes Gateway and GPT-Live Voice Engine.

    Guarantees:
    - Never exposes ``HERMES_SESSION_TOKEN``, ``ADMIN_TOKEN``, Bearer tokens, query tokens,
      or raw stack traces in any diagnostic field.
    - Reports Hermes Gateway and GPT-Live Voice Engine statuses independently so operators can
      identify which service is affected when one fails and recovers.
    """

    def __init__(
        self,
        config: BridgeConfig,
        hermes: HermesClient,
        voice_engine: VoiceEngine,
        *,
        hermes_probe: HermesProbe | None = None,
    ) -> None:
        self._config = config
        self._hermes = hermes
        self._voice_engine = voice_engine
        self._hermes_probe = hermes_probe

    def update_config(self, config: BridgeConfig) -> None:
        """Keep diagnostic redaction aligned with updated runtime bridge config."""
        self._config = config

    def _sanitize(self, text: str) -> str:
        cleaned = sanitize_sensitive_text(text, self._config.hermes_session_token)
        cleaned = sanitize_sensitive_text(cleaned, self._config.admin_token)
        cleaned = _GENERIC_BEARER_RE.sub("Bearer [REDACTED]", cleaned)
        cleaned = _GENERIC_SECRET_PARAM_RE.sub(r"\1=[REDACTED]", cleaned)
        cleaned = _GENERIC_JSON_SECRET_RE.sub(r"\1[REDACTED]\3", cleaned)
        # Strip any newline stack fragments; keep single concise operator-facing sentence.
        single_line = " ".join(cleaned.splitlines()).strip()
        if len(single_line) > 240:
            single_line = single_line[:237] + "..."
        return single_line

    async def check_hermes(self) -> dict[str, Any]:
        """Verify Hermes Gateway WebSocket/API connectivity independently."""
        started = time.monotonic()
        try:
            if self._hermes_probe is not None:
                ok = await self._hermes_probe()
                latency_ms = round((time.monotonic() - started) * 1000.0, 1)
                if ok:
                    return {
                        "service": "hermes",
                        "name": "Hermes Gateway",
                        "ok": True,
                        "status": "ok",
                        "summary": "Connected to Hermes Gateway.",
                        "latency_ms": latency_ms,
                    }
                return {
                    "service": "hermes",
                    "name": "Hermes Gateway",
                    "ok": False,
                    "status": "fault",
                    "summary": "Hermes Gateway connection check failed.",
                    "latency_ms": latency_ms,
                }

            if not self._hermes.is_ws_connected:
                await self._hermes.connect()
            latency_ms = round((time.monotonic() - started) * 1000.0, 1)
            return {
                "service": "hermes",
                "name": "Hermes Gateway",
                "ok": True,
                "status": "ok",
                "summary": "Connected to Hermes Gateway.",
                "latency_ms": latency_ms,
            }
        except HermesRpcError as exc:
            latency_ms = round((time.monotonic() - started) * 1000.0, 1)
            detail = self._sanitize(str(exc)) or "Hermes Gateway request failed."
            return {
                "service": "hermes",
                "name": "Hermes Gateway",
                "ok": False,
                "status": "fault",
                "summary": detail,
                "latency_ms": latency_ms,
            }
        except Exception as exc:
            latency_ms = round((time.monotonic() - started) * 1000.0, 1)
            detail = self._sanitize(str(exc)) or "Hermes Gateway is unreachable."
            return {
                "service": "hermes",
                "name": "Hermes Gateway",
                "ok": False,
                "status": "fault",
                "summary": detail,
                "latency_ms": latency_ms,
            }

    async def check_gpt_live(self) -> dict[str, Any]:
        """Verify Hermes-configured GPT-Live voice readiness independently."""
        started = time.monotonic()
        try:
            status = await self._voice_engine.check_preflight()
            latency_ms = round((time.monotonic() - started) * 1000.0, 1)
            engine_status = status.engines.get("gpt-live") or status.engines.get("gpt_live")
            if engine_status is None and status.engines:
                engine_status = next(iter(status.engines.values()))
            source = self._sanitize(
                engine_status.source
                if engine_status is not None and engine_status.source
                else "Hermes GPT-Live"
            )
            auth_mode = self._sanitize(
                engine_status.auth
                if engine_status is not None and engine_status.auth
                else "auto"
            )
            model = (
                self._sanitize(engine_status.model)
                if engine_status is not None and engine_status.model
                else None
            )
            voice = (
                self._sanitize(engine_status.voice)
                if engine_status is not None and engine_status.voice
                else ""
            )
            voices = [dict(v) for v in voices_for_gpt_live_status(source, auth_mode)]
            model_suffix = f" ({model})" if model else ""
            voice_suffix = f" · Voice: {voice}" if voice else ""
            return {
                "service": "gpt_live",
                "name": "GPT-Live Voice",
                "ok": True,
                "status": "ok",
                "summary": f"Ready via {source or 'Hermes GPT-Live'}{model_suffix}{voice_suffix}.",
                "auth_mode": auth_mode,
                "source": source,
                "model": model,
                "voice": voice,
                "voices": voices,
                "latency_ms": latency_ms,
            }
        except SubscriptionAuthError as exc:
            latency_ms = round((time.monotonic() - started) * 1000.0, 1)
            detail = self._sanitize(str(exc)) or "Hermes GPT-Live voice is unavailable."
            return {
                "service": "gpt_live",
                "name": "GPT-Live Voice",
                "ok": False,
                "status": "fault",
                "summary": detail,
                "latency_ms": latency_ms,
            }
        except (HermesRpcError, VoiceConnectionError) as exc:
            latency_ms = round((time.monotonic() - started) * 1000.0, 1)
            detail = self._sanitize(str(exc)) or "GPT-Live voice check failed."
            return {
                "service": "gpt_live",
                "name": "GPT-Live Voice",
                "ok": False,
                "status": "fault",
                "summary": detail,
                "latency_ms": latency_ms,
            }
        except Exception as exc:
            latency_ms = round((time.monotonic() - started) * 1000.0, 1)
            detail = self._sanitize(str(exc)) or "GPT-Live voice service is unreachable."
            return {
                "service": "gpt_live",
                "name": "GPT-Live Voice",
                "ok": False,
                "status": "fault",
                "summary": detail,
                "latency_ms": latency_ms,
            }

    async def run_all(self) -> dict[str, Any]:
        """Run both independent checks and return a sanitized diagnostic report."""
        hermes_res = await self.check_hermes()
        gpt_live_res = await self.check_gpt_live()
        if not hermes_res["ok"] and not gpt_live_res["ok"]:
            if "voice-live" in gpt_live_res.get("summary", "").lower():
                gpt_live_res = {
                    **gpt_live_res,
                    "summary": "Cannot verify GPT-Live readiness while Hermes Gateway is unreachable.",
                }
        overall_ok = bool(hermes_res["ok"] and gpt_live_res["ok"])
        return {
            "ok": overall_ok,
            "checked_at": round(time.time(), 3),
            "services": {
                "hermes": hermes_res,
                "gpt_live": gpt_live_res,
            },
        }
