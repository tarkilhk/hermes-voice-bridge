"""Reusable inbound test seam: SimulatedRoomClient speaking the real /ws/room/{room_id} protocol."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import aiohttp


class SimulatedRoomClient:
    """In-process simulated room speaker/microphone client connecting via real WebSocket.

    Speaks the exact thin device protocol exposed by ``WS /ws/room/{room_id}``:
    binary 24 kHz mono s16le PCM16 frames and JSON control frames. Zero disk persistence.
    """

    def __init__(
        self,
        base_url: str,
        room_id: str,
        *,
        device_id: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.room_id = room_id
        self.device_id = device_id or f"{room_id}-sim-1"

        self._http: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._condition = asyncio.Condition()

        # Recorded inbound traffic (in memory only).
        self.all_control_frames: list[dict[str, Any]] = []
        self.states: list[str] = []
        self.transcripts: list[dict[str, Any]] = []
        self.alerts: list[dict[str, Any]] = []
        self.playback_flushes: list[dict[str, Any]] = []
        self.session_ended_events: list[dict[str, Any]] = []
        self.room_statuses: list[dict[str, Any]] = []
        self.admin_commands: list[dict[str, Any]] = []
        self.received_audio_chunks: list[bytes] = []
        self.total_received_audio_bytes: int = 0
        self.closed_by_server: bool = False

    @property
    def current_state(self) -> str:
        return self.states[-1] if self.states else "idle"

    @property
    def is_connected(self) -> bool:
        return self._ws is not None and not self._ws.closed

    async def __aenter__(self) -> SimulatedRoomClient:
        await self.connect()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def connect(self) -> None:
        if self.is_connected:
            return
        ws_base = self.base_url.replace("http://", "ws://", 1).replace("https://", "wss://", 1)
        query = urlencode({"device_id": self.device_id})
        url = f"{ws_base}/ws/room/{self.room_id}?{query}"

        self._http = aiohttp.ClientSession()
        self._ws = await self._http.ws_connect(url)
        self._reader_task = asyncio.create_task(
            self._reader_loop(),
            name=f"sim-room-reader-{self.room_id}",
        )
        # Wait for the initial state frame from the bridge.
        await self.wait_for_control("state", timeout_s=5.0)

    async def close(self) -> None:
        ws = self._ws
        self._ws = None
        if ws is not None and not ws.closed:
            await ws.close()
        task = self._reader_task
        self._reader_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        http = self._http
        self._http = None
        if http is not None and not http.closed:
            await http.close()

    async def send_control(self, payload: dict[str, Any]) -> None:
        if self._ws is None or self._ws.closed:
            raise RuntimeError("SimulatedRoomClient WebSocket is not connected")
        await self._ws.send_str(json.dumps(payload, ensure_ascii=False))

    async def wake(self, *, device_id: str | None = None) -> None:
        await self.send_control(
            {"type": "wake", "device_id": device_id or self.device_id}
        )

    async def send_audio(self, pcm_bytes: bytes) -> None:
        if self._ws is None or self._ws.closed:
            raise RuntimeError("SimulatedRoomClient WebSocket is not connected")
        await self._ws.send_bytes(pcm_bytes)

    async def hangup(self) -> None:
        await self.send_control({"type": "hangup"})

    async def barge_in(self) -> None:
        await self.send_control({"type": "barge_in"})

    async def playback_done(self) -> None:
        await self.send_control({"type": "playback_done"})

    async def send_telemetry(
        self,
        *,
        state: str | None = None,
        capture_mode: str | None = None,
        volume: int | None = None,
        wake_sensitivity: float | None = None,
        missing_report: bool = False,
    ) -> None:
        payload: dict[str, Any] = {"type": "device_telemetry"}
        if state is not None:
            payload["state"] = state
        if capture_mode is not None:
            payload["capture_mode"] = capture_mode
        if volume is not None:
            payload["volume"] = volume
        if wake_sensitivity is not None:
            payload["wake_sensitivity"] = wake_sensitivity
        if missing_report:
            payload["missing_report"] = True
        await self.send_control(payload)

    async def connect_as_device(
        self,
        *,
        display_name: str | None = None,
        room_id: str | None = None,
        paired: bool = False,
    ) -> None:
        if self.is_connected:
            return
        ws_base = self.base_url.replace("http://", "ws://", 1).replace("https://", "wss://", 1)
        params: dict[str, str] = {"paired": "true" if paired else "false"}
        if display_name:
            params["name"] = display_name
        if room_id:
            params["room_id"] = room_id
        url = f"{ws_base}/ws/device/{self.device_id}?{urlencode(params)}"
        self._http = aiohttp.ClientSession()
        self._ws = await self._http.ws_connect(url)
        self._reader_task = asyncio.create_task(
            self._reader_loop(),
            name=f"sim-device-reader-{self.device_id}",
        )

    async def wait_for_control(
        self,
        frame_type: str,
        *,
        start_index: int = 0,
        predicate: Callable[[dict[str, Any]], bool] | None = None,
        timeout_s: float = 10.0,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        async with self._condition:
            while True:
                for frame in self.all_control_frames[start_index:]:
                    if frame.get("type") == frame_type and (predicate is None or predicate(frame)):
                        return frame
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out waiting for control frame {frame_type!r} "
                        f"(seen={self.all_control_frames[start_index:]!r})"
                    )
                await asyncio.wait_for(self._condition.wait(), timeout=remaining)

    async def wait_for_state(
        self,
        state: str,
        *,
        start_index: int = 0,
        timeout_s: float = 10.0,
    ) -> dict[str, Any]:
        return await self.wait_for_control(
            "state",
            start_index=start_index,
            predicate=lambda f: f.get("state") == state,
            timeout_s=timeout_s,
        )

    async def wait_for_audio_bytes(
        self,
        min_bytes: int,
        *,
        timeout_s: float = 10.0,
    ) -> bytes:
        deadline = time.monotonic() + timeout_s
        async with self._condition:
            while self.total_received_audio_bytes < min_bytes:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out waiting for {min_bytes} audio bytes "
                        f"(received={self.total_received_audio_bytes})"
                    )
                await asyncio.wait_for(self._condition.wait(), timeout=remaining)
            return b"".join(self.received_audio_chunks)

    async def _reader_loop(self) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.BINARY:
                    async with self._condition:
                        self.received_audio_chunks.append(msg.data)
                        self.total_received_audio_bytes += len(msg.data)
                        self._condition.notify_all()
                elif msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        frame = json.loads(msg.data)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(frame, dict):
                        continue
                    async with self._condition:
                        self.all_control_frames.append(frame)
                        ftype = frame.get("type")
                        if ftype == "state" and isinstance(frame.get("state"), str):
                            self.states.append(frame["state"])
                        elif ftype == "transcript":
                            self.transcripts.append(frame)
                        elif ftype == "alert":
                            self.alerts.append(frame)
                        elif ftype == "playback_flush":
                            self.playback_flushes.append(frame)
                        elif ftype == "session_ended":
                            self.session_ended_events.append(frame)
                        elif ftype == "room_status":
                            self.room_statuses.append(frame)
                        elif ftype == "admin_command":
                            self.admin_commands.append(frame)
                        self._condition.notify_all()
                elif msg.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.ERROR,
                ):
                    self.closed_by_server = True
                    async with self._condition:
                        self._condition.notify_all()
                    break
        except asyncio.CancelledError:
            raise
