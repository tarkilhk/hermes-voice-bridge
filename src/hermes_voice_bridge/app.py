"""Headless Hermes Voice Bridge HTTP/WebSocket server entrypoint."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from aiohttp import web

from hermes_voice_bridge.admin.auth import AdminAuthManager
from hermes_voice_bridge.admin.diagnostics import AdminDiagnosticsService
from hermes_voice_bridge.admin.registry import DeviceRegistry
from hermes_voice_bridge.admin.store import BridgeStateStore
from hermes_voice_bridge.admin.wake_words import WakeWordLibrary
from hermes_voice_bridge.config import BridgeConfig
from hermes_voice_bridge.coordinator.resilience import VoiceResiliencePolicy
from hermes_voice_bridge.coordinator.rooms import RoomCoordinator
from hermes_voice_bridge.coordinator.session import (
    ResiliencePolicy,
    RoomSessionProvider,
    VoiceCoordinator,
)
from hermes_voice_bridge.coordinator.utterance import (
    DEFAULT_DELEGATION_HOLD_MAX_S,
    DEFAULT_DELEGATION_SETTLE_S,
)
from hermes_voice_bridge.hermes.client import HermesClient
from hermes_voice_bridge.transport.room_ws import create_room_app
from hermes_voice_bridge.voice.engine import GptLiveEngine, VoiceEngine
from hermes_voice_bridge.voice.speaker_id import HouseholdSpeakerMatcher

logger = logging.getLogger(__name__)


class BridgeServer:
    """Lifecycle wrapper running ``VoiceCoordinator`` behind the aiohttp room transport."""

    def __init__(
        self,
        config: BridgeConfig,
        *,
        host: str | None = None,
        port: int | None = None,
        hermes_client: HermesClient | None = None,
        voice_engine: VoiceEngine | None = None,
        room_provider: RoomSessionProvider | None = None,
        resilience_policy: ResiliencePolicy | None = None,
        device_registry: DeviceRegistry | None = None,
        speaker_matcher: HouseholdSpeakerMatcher | None = None,
        admin_auth: AdminAuthManager | None = None,
        admin_diagnostics: AdminDiagnosticsService | None = None,
        delegation_settle_s: float = DEFAULT_DELEGATION_SETTLE_S,
        delegation_hold_max_s: float = DEFAULT_DELEGATION_HOLD_MAX_S,
        aside_settle_s: float | None = None,
    ) -> None:
        self._state_store = (
            BridgeStateStore(config.bridge_state_path) if config.bridge_state_path else None
        )
        persisted = self._state_store.load() if self._state_store is not None else None
        persisted_token = (
            self._state_store.load_hermes_token() if self._state_store is not None else None
        )
        config_updates: dict[str, Any] = {}
        if persisted is not None and persisted.hermes is not None:
            if persisted.hermes.hermes_base_url is not None:
                config_updates["hermes_base_url"] = persisted.hermes.hermes_base_url
            if persisted.hermes.hermes_profile is not None:
                config_updates["hermes_profile"] = persisted.hermes.hermes_profile
            if persisted.hermes.inject_developer_persona is not None:
                config_updates["inject_developer_persona"] = (
                    persisted.hermes.inject_developer_persona
                )
            if persisted.hermes.developer_persona is not None:
                config_updates["developer_persona"] = persisted.hermes.developer_persona
        if persisted_token:
            config_updates["hermes_session_token"] = persisted_token
        if config_updates:
            config = replace(config, **config_updates)

        self._config = config
        self._host = config.bridge_host if host is None else host
        self._bind_port = config.bridge_port if port is None else port

        self._owns_hermes = hermes_client is None
        self._hermes = hermes_client or HermesClient(config)
        self._voice_engine: VoiceEngine = voice_engine or GptLiveEngine(self._hermes, config)
        rooms_state_path = (
            Path(config.bridge_state_path).parent / "rooms.json"
            if config.bridge_state_path
            else None
        )
        self._room_provider: RoomSessionProvider = room_provider or RoomCoordinator.from_config(
            config,
            state_path=rooms_state_path,
        )
        self._resilience_policy: ResiliencePolicy = (
            resilience_policy or VoiceResiliencePolicy(config=config)
        )
        if persisted is not None:
            if persisted.silence_timeout_s is not None:
                setter = getattr(self._resilience_policy, "set_silence_timeout_s", None)
                if callable(setter):
                    setter(persisted.silence_timeout_s)
            if persisted.room_inactivity_timeout_s is not None:
                setter = getattr(self._room_provider, "set_inactivity_timeout_s", None)
                if callable(setter):
                    setter(persisted.room_inactivity_timeout_s)

        wake_word_dir = (
            Path(config.bridge_state_path).parent / "wake_words"
            if config.bridge_state_path
            else None
        )
        self._wake_word_library = WakeWordLibrary(storage_dir=wake_word_dir)

        speakers_path = (
            Path(config.bridge_state_path).parent / "speakers.json"
            if config.bridge_state_path
            else None
        )
        self._speaker_matcher = speaker_matcher or HouseholdSpeakerMatcher(
            storage_path=speakers_path
        )

        self._device_registry = device_registry or DeviceRegistry(
            stale_after_s=config.admin_telemetry_stale_s,
            state_store=self._state_store,
            wake_word_library=self._wake_word_library,
        )
        if persisted is not None and persisted.devices:
            self._device_registry.hydrate_devices(persisted.devices)
        self._coordinator = VoiceCoordinator(
            config,
            self._hermes,
            self._voice_engine,
            room_provider=self._room_provider,
            resilience_policy=self._resilience_policy,
            device_registry=self._device_registry,
            speaker_matcher=self._speaker_matcher,
            delegation_settle_s=delegation_settle_s,
            delegation_hold_max_s=delegation_hold_max_s,
            aside_settle_s=aside_settle_s,
        )
        self._device_registry.bind_timeouts_provider(self._coordinator.get_timeout_settings)
        self._device_registry.bind_hermes_provider(self._coordinator.get_hermes_settings)
        self._app = create_room_app(
            self._coordinator,
            admin_auth=admin_auth,
            admin_diagnostics=admin_diagnostics,
        )
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self.port: int = self._bind_port

    @property
    def config(self) -> BridgeConfig:
        return self._config

    @property
    def hermes(self) -> HermesClient:
        return self._hermes

    @property
    def coordinator(self) -> VoiceCoordinator:
        return self._coordinator

    @property
    def device_registry(self) -> DeviceRegistry:
        return self._device_registry

    @property
    def speaker_matcher(self) -> HouseholdSpeakerMatcher:
        return self._speaker_matcher

    @property
    def app(self) -> web.Application:
        return self._app

    @property
    def base_url(self) -> str:
        display_host = "127.0.0.1" if self._host in ("0.0.0.0", "::") else self._host
        return f"http://{display_host}:{self.port}"

    def ws_url(self, room_id: str, *, device_id: str | None = None) -> str:
        ws_base = self.base_url.replace("http://", "ws://", 1).replace("https://", "wss://", 1)
        if device_id:
            return f"{ws_base}/ws/room/{room_id}?device_id={device_id}"
        return f"{ws_base}/ws/room/{room_id}"

    async def __aenter__(self) -> BridgeServer:
        await self.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def start(self) -> None:
        """Start listening on ``host:port``."""
        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self._host, self._bind_port)
        await self._site.start()
        server = self._site._server
        if server is not None and server.sockets:  # type: ignore[union-attr]
            self.port = int(server.sockets[0].getsockname()[1])  # type: ignore[union-attr]
        logger.info("Hermes Voice Bridge listening on http://%s:%d", self._host, self.port)

    async def close(self) -> None:
        """Gracefully close active calls, Hermes client, and HTTP/WS transport."""
        await self._coordinator.close()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None
        if self._owns_hermes:
            await self._hermes.close()


async def serve_forever(config: BridgeConfig) -> None:
    """Run the headless bridge server until interrupted by SIGINT or SIGTERM."""
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    async with BridgeServer(config):
        await stop_event.wait()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hermes-voice-bridge",
        description="Run the headless Hermes Voice Bridge server.",
    )
    parser.add_argument("--host", help="Override BRIDGE_HOST")
    parser.add_argument("--port", type=int, help="Override BRIDGE_PORT")
    parser.add_argument("--hermes-url", help="Override HERMES_BASE_URL")
    parser.add_argument("--token", help="Override HERMES_SESSION_TOKEN")
    parser.add_argument("--profile", help="Override HERMES_PROFILE")
    parser.add_argument("--admin-token", help="Override ADMIN_TOKEN")
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity (default: INFO)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    config = BridgeConfig.from_env()
    updates: dict[str, Any] = {}
    if args.host:
        updates["bridge_host"] = args.host
    if args.port is not None:
        updates["bridge_port"] = args.port
    if args.hermes_url:
        updates["hermes_base_url"] = args.hermes_url
    if args.token is not None:
        updates["hermes_session_token"] = args.token
    if args.profile is not None:
        updates["hermes_profile"] = args.profile
    if args.admin_token is not None:
        updates["admin_token"] = args.admin_token
    if updates:
        config = replace(config, **updates)

    try:
        asyncio.run(serve_forever(config))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
