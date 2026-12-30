"""aiohttp Room Audio Transport serving ``/healthz``, browser simulator, and ``WS /ws/room/{room_id}``."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from hermes_voice_bridge.admin.auth import AdminAuthManager
from hermes_voice_bridge.admin.diagnostics import AdminDiagnosticsService
from hermes_voice_bridge.admin.routes import mount_admin_routes, render_admin_index
from hermes_voice_bridge.coordinator.session import VoiceCoordinator
from hermes_voice_bridge.voice.audio import (
    AUDIO_SAMPLE_RATE,
    MAX_SUPPORTED_SAMPLE_RATE,
    MIN_SUPPORTED_SAMPLE_RATE,
    PcmStreamResampler,
)

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
COORDINATOR_APP_KEY: web.AppKey[VoiceCoordinator] = web.AppKey("coordinator", VoiceCoordinator)


def _parse_sample_rate_param(request: web.Request, name: str) -> int:
    raw = request.query.get(name)
    if raw is None or not raw.strip():
        return AUDIO_SAMPLE_RATE
    try:
        rate = int(raw.strip())
    except ValueError:
        raise web.HTTPBadRequest(text=f"Invalid {name}: must be an integer") from None
    if not (MIN_SUPPORTED_SAMPLE_RATE <= rate <= MAX_SUPPORTED_SAMPLE_RATE):
        raise web.HTTPBadRequest(
            text=(
                f"Invalid {name}: must be between {MIN_SUPPORTED_SAMPLE_RATE} "
                f"and {MAX_SUPPORTED_SAMPLE_RATE}"
            )
        )
    return rate


class WebSocketRoomSink:
    """``RoomTransportSink`` implementation wrapping an ``aiohttp.web.WebSocketResponse``."""

    def __init__(
        self,
        ws: web.WebSocketResponse,
        *,
        out_sample_rate: int = AUDIO_SAMPLE_RATE,
    ) -> None:
        self._ws = ws
        self._out_resampler = PcmStreamResampler(AUDIO_SAMPLE_RATE, out_sample_rate)

    @property
    def is_closed(self) -> bool:
        return self._ws.closed

    async def send_json(self, payload: dict[str, Any]) -> None:
        if self._ws.closed:
            return
        if payload.get("type") == "playback_flush":
            self._out_resampler.reset()
        await self._ws.send_str(json.dumps(payload, ensure_ascii=False))

    async def send_audio(self, pcm_bytes: bytes) -> None:
        if self._ws.closed or not pcm_bytes:
            return
        out_bytes = self._out_resampler.resample(pcm_bytes)
        if not out_bytes:
            return
        await self._ws.send_bytes(out_bytes)


def create_room_app(
    coordinator: VoiceCoordinator,
    *,
    static_dir: Path = STATIC_DIR,
    admin_auth: AdminAuthManager | None = None,
    admin_diagnostics: AdminDiagnosticsService | None = None,
) -> web.Application:
    """Create the ``aiohttp.web.Application`` for the thin room audio WebSocket protocol."""
    app = web.Application()
    app[COORDINATOR_APP_KEY] = coordinator

    auth_mgr, diag_svc = mount_admin_routes(
        app,
        coordinator=coordinator,
        auth=admin_auth,
        diagnostics=admin_diagnostics,
    )

    async def handle_healthz(request: web.Request) -> web.Response:
        # When ADMIN_TOKEN is configured, keep device/room status private from unauthorized callers.
        if auth_mgr.is_configured and not auth_mgr.is_authenticated(request):
            return web.json_response({"ok": True, "status": "ok"})
        return web.json_response(
            {
                "ok": True,
                "status": "ok",
                "active_room_id": coordinator.active_room_id,
                "state": coordinator.active_state,
                "connected_rooms": coordinator.connected_rooms,
                "rooms": coordinator.get_rooms_snapshot(),
            }
        )

    async def handle_index(request: web.Request) -> web.StreamResponse:
        if request.headers.get("X-Ingress-Path"):
            return render_admin_index(request)
        index_path = static_dir / "index.html"
        if not index_path.is_file():
            raise web.HTTPNotFound(text="Simulator UI not found")
        return web.FileResponse(index_path)

    def _effective_room_id(device_id: str, fallback_room_id: str | None) -> str | None:
        rec = coordinator.device_registry.get_device(device_id)
        if rec is not None and rec.room_id:
            return str(rec.room_id)
        return fallback_room_id

    async def handle_room_ws(request: web.Request) -> web.StreamResponse:
        room_id = request.match_info["room_id"].strip()
        if not room_id:
            raise web.HTTPBadRequest(text="room_id must be non-empty")

        query_device_id = request.query.get("device_id")
        device_id = query_device_id.strip() if query_device_id and query_device_id.strip() else None
        effective_device_id = device_id or f"{room_id}-device"
        display_name = request.query.get("name")
        report_telemetry = request.query.get("report_telemetry", "1").lower() not in (
            "0",
            "false",
            "no",
        )

        in_rate = _parse_sample_rate_param(request, "in_rate")
        out_rate = _parse_sample_rate_param(request, "out_rate")
        in_resampler = PcmStreamResampler(in_rate, AUDIO_SAMPLE_RATE)

        ws = web.WebSocketResponse(heartbeat=30.0)
        await ws.prepare(request)
        sink = WebSocketRoomSink(ws, out_sample_rate=out_rate)

        await coordinator.attach_room(
            room_id,
            sink,
            device_id=device_id,
            display_name=display_name,
            paired=True,
            report_telemetry=report_telemetry,
        )

        try:
            async for msg in ws:
                current_room_id = _effective_room_id(effective_device_id, room_id) or room_id
                if msg.type == WSMsgType.BINARY:
                    if coordinator.device_registry.feed_local_capture_audio(
                        effective_device_id, msg.data, in_rate=in_rate
                    ):
                        continue
                    pcm_24k = in_resampler.resample(msg.data)
                    if pcm_24k:
                        coordinator.push_room_audio(current_room_id, pcm_24k, sink=sink)
                elif msg.type == WSMsgType.TEXT:
                    await _handle_control_frame(
                        coordinator,
                        sink,
                        room_id=current_room_id,
                        default_device_id=device_id,
                        registered_device_id=effective_device_id,
                        allow_device_override=True,
                        require_paired=False,
                        raw=msg.data,
                    )
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED):
                    break
                elif msg.type == WSMsgType.ERROR:
                    logger.debug("Room %s WebSocket error: %s", current_room_id, ws.exception())
                    break
        finally:
            final_room_id = _effective_room_id(effective_device_id, room_id) or room_id
            await coordinator.detach_room(final_room_id, sink)

        return ws

    async def handle_device_ws(request: web.Request) -> web.StreamResponse:
        device_id = request.match_info["device_id"].strip()
        if not device_id:
            raise web.HTTPBadRequest(text="device_id must be non-empty")

        existing = coordinator.device_registry.get_device(device_id)
        if existing is not None and existing.connected and existing.sink is not None and not existing.sink.is_closed:
            raise web.HTTPConflict(text="Device is already connected")

        display_name = request.query.get("name")
        query_room = request.query.get("room_id")
        initial_room = query_room.strip() if query_room and query_room.strip() else None
        # Pairing is server-authoritative for already-known devices.
        paired = (
            existing.paired
            if existing is not None
            else request.query.get("paired", "false").lower() in ("1", "true", "yes")
        )
        report_telemetry = request.query.get("report_telemetry", "1").lower() not in (
            "0",
            "false",
            "no",
        )

        in_rate = _parse_sample_rate_param(request, "in_rate")
        out_rate = _parse_sample_rate_param(request, "out_rate")
        in_resampler = PcmStreamResampler(in_rate, AUDIO_SAMPLE_RATE)

        ws = web.WebSocketResponse(heartbeat=30.0)
        await ws.prepare(request)
        sink = WebSocketRoomSink(ws, out_sample_rate=out_rate)

        await coordinator.attach_device(
            device_id,
            sink,
            room_id=initial_room,
            display_name=display_name,
            paired=paired,
            report_telemetry=report_telemetry,
        )

        try:
            async for msg in ws:
                rec = coordinator.device_registry.get_device(device_id)
                is_paired = bool(rec is not None and rec.paired)
                current_room_id = _effective_room_id(device_id, initial_room)
                if msg.type == WSMsgType.BINARY:
                    if coordinator.device_registry.feed_local_capture_audio(
                        device_id, msg.data, in_rate=in_rate
                    ):
                        continue
                    if is_paired and current_room_id:
                        pcm_24k = in_resampler.resample(msg.data)
                        if pcm_24k:
                            coordinator.push_room_audio(current_room_id, pcm_24k, sink=sink)
                elif msg.type == WSMsgType.TEXT:
                    await _handle_control_frame(
                        coordinator,
                        sink,
                        room_id=current_room_id,
                        default_device_id=device_id,
                        registered_device_id=device_id,
                        allow_device_override=False,
                        require_paired=True,
                        raw=msg.data,
                    )
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED):
                    break
                elif msg.type == WSMsgType.ERROR:
                    logger.debug("Device %s WebSocket error: %s", device_id, ws.exception())
                    break
        finally:
            await coordinator.detach_device(device_id, sink)

        return ws

    app.router.add_get("/healthz", handle_healthz)
    app.router.add_get("/", handle_index)
    app.router.add_get("/ws/room/{room_id}", handle_room_ws)
    app.router.add_get("/ws/device/{device_id}", handle_device_ws)
    if static_dir.is_dir():
        app.router.add_static("/static", static_dir, show_index=False)

    return app


async def _handle_control_frame(
    coordinator: VoiceCoordinator,
    sink: WebSocketRoomSink,
    *,
    room_id: str | None,
    default_device_id: str | None,
    registered_device_id: str,
    allow_device_override: bool = True,
    require_paired: bool = False,
    raw: str,
) -> None:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        await sink.send_json(
            {"type": "alert", "code": "voice_error", "message": "Invalid JSON control frame"}
        )
        return

    if not isinstance(payload, dict):
        await sink.send_json(
            {"type": "alert", "code": "voice_error", "message": "Control frame must be a JSON object"}
        )
        return

    frame_type = payload.get("type")
    if frame_type in ("wake", "hangup", "barge_in", "playback_done") and require_paired:
        rec = coordinator.device_registry.get_device(registered_device_id)
        if rec is None or not rec.paired:
            await sink.send_json(
                {
                    "type": "alert",
                    "code": "voice_error",
                    "message": "Device must be paired before participating in room calls.",
                }
            )
            return

    if frame_type == "wake":
        if not room_id:
            await sink.send_json(
                {
                    "type": "alert",
                    "code": "voice_error",
                    "message": "Device must be paired and assigned to a room before waking.",
                }
            )
            return
        frame_device = payload.get("device_id") if allow_device_override else None
        effective_device = (
            frame_device.strip()
            if isinstance(frame_device, str) and frame_device.strip()
            else default_device_id
        )
        await coordinator.wake(room_id, device_id=effective_device, sink=sink)
    elif frame_type == "hangup":
        if room_id:
            await coordinator.hangup(room_id, reason="client_hangup", sink=sink)
    elif frame_type == "barge_in":
        if room_id:
            await coordinator.handle_barge_in(room_id, source="client_frame", sink=sink)
    elif frame_type == "playback_done":
        if room_id:
            await coordinator.handle_playback_done(room_id, sink=sink)
    elif frame_type == "device_telemetry":
        muted_raw = payload.get("muted")
        await coordinator.device_registry.record_device_telemetry(
            registered_device_id,
            state=payload.get("state"),
            capture_mode=payload.get("capture_mode"),
            volume=payload.get("volume"),
            wake_sensitivity=payload.get("wake_sensitivity"),
            wake_word_id=payload.get("wake_word_id"),
            available_wake_words=payload.get("available_wake_words"),
            muted=muted_raw if isinstance(muted_raw, bool) else None,
            missing_report=bool(payload.get("missing_report", False)),
        )
    elif frame_type == "wake_test_detected":
        await coordinator.device_registry.record_wake_test_detected(
            registered_device_id,
            wake_word=str(payload.get("wake_word") or ""),
            wake_word_id=str(payload.get("wake_word_id") or ""),
        )
    elif frame_type == "local_capture_done":
        coordinator.device_registry.finish_local_capture(registered_device_id)
    elif frame_type == "heartbeat":
        await coordinator.device_registry.record_device_telemetry(registered_device_id)
    else:
        logger.debug("Ignoring unknown room control frame type %r for room %s", frame_type, room_id)
