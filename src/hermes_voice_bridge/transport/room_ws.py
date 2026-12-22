"""aiohttp Room Audio Transport serving ``/healthz``, browser simulator, and ``WS /ws/room/{room_id}``."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from hermes_voice_bridge.coordinator.session import VoiceCoordinator

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
COORDINATOR_APP_KEY: web.AppKey[VoiceCoordinator] = web.AppKey("coordinator", VoiceCoordinator)


class WebSocketRoomSink:
    """``RoomTransportSink`` implementation wrapping an ``aiohttp.web.WebSocketResponse``."""

    def __init__(self, ws: web.WebSocketResponse) -> None:
        self._ws = ws

    @property
    def is_closed(self) -> bool:
        return self._ws.closed

    async def send_json(self, payload: dict[str, Any]) -> None:
        if self._ws.closed:
            return
        await self._ws.send_str(json.dumps(payload, ensure_ascii=False))

    async def send_audio(self, pcm_bytes: bytes) -> None:
        if self._ws.closed or not pcm_bytes:
            return
        await self._ws.send_bytes(pcm_bytes)


def create_room_app(
    coordinator: VoiceCoordinator,
    *,
    static_dir: Path = STATIC_DIR,
) -> web.Application:
    """Create the ``aiohttp.web.Application`` for the thin room audio WebSocket protocol."""
    app = web.Application()
    app[COORDINATOR_APP_KEY] = coordinator

    async def handle_healthz(_: web.Request) -> web.Response:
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

    async def handle_index(_: web.Request) -> web.StreamResponse:
        index_path = static_dir / "index.html"
        if not index_path.is_file():
            raise web.HTTPNotFound(text="Simulator UI not found")
        return web.FileResponse(index_path)

    async def handle_room_ws(request: web.Request) -> web.StreamResponse:
        room_id = request.match_info["room_id"].strip()
        if not room_id:
            raise web.HTTPBadRequest(text="room_id must be non-empty")

        query_device_id = request.query.get("device_id")
        device_id = query_device_id.strip() if query_device_id and query_device_id.strip() else None

        ws = web.WebSocketResponse(heartbeat=30.0)
        await ws.prepare(request)
        sink = WebSocketRoomSink(ws)

        await coordinator.attach_room(room_id, sink, device_id=device_id)

        try:
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    coordinator.push_room_audio(room_id, msg.data)
                elif msg.type == WSMsgType.TEXT:
                    await _handle_control_frame(
                        coordinator,
                        sink,
                        room_id=room_id,
                        default_device_id=device_id,
                        raw=msg.data,
                    )
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED):
                    break
                elif msg.type == WSMsgType.ERROR:
                    logger.debug("Room %s WebSocket error: %s", room_id, ws.exception())
                    break
        finally:
            await coordinator.detach_room(room_id, sink)

        return ws

    app.router.add_get("/healthz", handle_healthz)
    app.router.add_get("/", handle_index)
    app.router.add_get("/ws/room/{room_id}", handle_room_ws)
    if static_dir.is_dir():
        app.router.add_static("/static", static_dir, show_index=False)

    return app


async def _handle_control_frame(
    coordinator: VoiceCoordinator,
    sink: WebSocketRoomSink,
    *,
    room_id: str,
    default_device_id: str | None,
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
    if frame_type == "wake":
        frame_device = payload.get("device_id")
        effective_device = (
            frame_device.strip()
            if isinstance(frame_device, str) and frame_device.strip()
            else default_device_id
        )
        await coordinator.wake(room_id, device_id=effective_device)
    elif frame_type == "hangup":
        await coordinator.hangup(room_id, reason="client_hangup")
    elif frame_type == "barge_in":
        await coordinator.handle_barge_in(room_id, source="client_frame")
    elif frame_type == "playback_done":
        await coordinator.handle_playback_done(room_id)
    else:
        logger.debug("Ignoring unknown room control frame type %r for room %s", frame_type, room_id)
