"""Authenticated Hermes Gateway REST and JSON-RPC WebSocket client."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlencode

import aiohttp

from hermes_voice_bridge.config import BridgeConfig
from hermes_voice_bridge.errors import HermesRpcError, sanitize_sensitive_text
from hermes_voice_bridge.hermes.models import (
    HermesEvent,
    HermesServerRequest,
    VoiceLiveSessionResponse,
    VoiceLiveStatus,
    normalize_gpt_live_voice,
)

EventCallback = Callable[[HermesEvent], Awaitable[None] | None]
ServerRequestHandler = Callable[[HermesServerRequest], Awaitable[dict[str, Any] | None]]

SERVER_REQUEST_METHODS = frozenset({"approval", "clarify"})


class HermesClient:
    """Client for unmodified Hermes Gateway HTTP/WS endpoints.

    Uses ``Authorization: Bearer <token>`` on REST endpoints (with optional ``?profile=``)
    and ``WS /api/ws?token=<token>`` for persistent JSON-RPC sessions, streaming events,
    stateless ``llm.oneshot`` calls, and server->client ``approval`` / ``clarify`` requests.
    """

    def __init__(
        self,
        config: BridgeConfig,
        *,
        request_timeout_s: float = 30.0,
        connect_timeout_s: float = 10.0,
    ) -> None:
        self._config = config
        self._request_timeout_s = request_timeout_s
        self._connect_timeout_s = connect_timeout_s

        self._http: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader_task: asyncio.Task[None] | None = None

        self._next_rpc_id = 0
        self._pending_rpcs: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._subscriptions: dict[str, str] = {}
        self._ready_event = asyncio.Event()
        self._ready_payload: dict[str, Any] | None = None
        self._ws_closed_error: Exception | None = None
        self._connect_lock = asyncio.Lock()

        self._event_callbacks: list[EventCallback] = []
        self._event_queues: list[tuple[str | None, asyncio.Queue[HermesEvent]]] = []
        self._server_request_handlers: dict[str, ServerRequestHandler] = {}
        self._server_request_queues: list[asyncio.Queue[HermesServerRequest]] = []
        self._background_tasks: set[asyncio.Task[None]] = set()

    @property
    def config(self) -> BridgeConfig:
        return self._config

    async def update_config(self, config: BridgeConfig) -> None:
        """Apply updated Hermes connection settings and reset any open gateway WebSocket."""
        self._config = config
        await self._close_ws()

    @property
    def is_ws_connected(self) -> bool:
        return self._ws is not None and not self._ws.closed and self._ready_event.is_set()

    @property
    def ready_payload(self) -> dict[str, Any] | None:
        return self._ready_payload

    async def __aenter__(self) -> HermesClient:
        try:
            await self.connect()
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    def _ensure_http(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            timeout = aiohttp.ClientTimeout(total=self._request_timeout_s)
            self._http = aiohttp.ClientSession(timeout=timeout)
        return self._http

    def _rest_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if self._config.hermes_session_token:
            headers["Authorization"] = f"Bearer {self._config.hermes_session_token}"
        return headers

    def _profile_params(self) -> dict[str, str]:
        if self._config.hermes_profile:
            return {"profile": self._config.hermes_profile}
        return {}

    async def get_voice_live_status(self) -> VoiceLiveStatus:
        """Query ``GET /api/audio/voice-live/status`` (read-only preflight)."""
        session = self._ensure_http()
        url = f"{self._config.hermes_base_url}/api/audio/voice-live/status"
        try:
            async with session.get(
                url,
                headers=self._rest_headers(),
                params=self._profile_params(),
            ) as resp:
                data = await self._parse_json_response(resp, endpoint="voice-live/status")
        except aiohttp.ClientError as exc:
            safe_detail = sanitize_sensitive_text(str(exc), self._config.hermes_session_token)
            raise HermesRpcError(f"Failed to query voice-live status: {safe_detail}") from None
        return VoiceLiveStatus.from_dict(data)

    async def create_voice_live_session(
        self,
        sdp: str,
        history: list[dict[str, Any]] | None = None,
        *,
        engine: str = "gpt-live",
    ) -> VoiceLiveSessionResponse:
        """Negotiate a GPT-Live WebRTC session via ``POST /api/audio/voice-live/session``.

        Preserves ``sdp`` byte-exact, including trailing CRLF.
        """
        session = self._ensure_http()
        url = f"{self._config.hermes_base_url}/api/audio/voice-live/session"
        payload: dict[str, Any] = {"engine": engine, "sdp": sdp}
        if history is not None:
            payload["history"] = history
        try:
            async with session.post(
                url,
                headers=self._rest_headers(),
                params=self._profile_params(),
                json=payload,
            ) as resp:
                data = await self._parse_json_response(resp, endpoint="voice-live/session")
        except aiohttp.ClientError as exc:
            safe_detail = sanitize_sensitive_text(str(exc), self._config.hermes_session_token)
            raise HermesRpcError(f"Failed to create voice-live session: {safe_detail}") from None
        return VoiceLiveSessionResponse.from_dict(data)

    async def release_voice_live_session(
        self,
        release_id: str,
        *,
        engine: str = "gpt-live",
    ) -> dict[str, Any]:
        """Best-effort server-side release via ``POST /api/audio/voice-live/release``."""
        session = self._ensure_http()
        url = f"{self._config.hermes_base_url}/api/audio/voice-live/release"
        payload: dict[str, Any] = {"engine": engine, "release_id": release_id}
        try:
            async with session.post(
                url,
                headers=self._rest_headers(),
                params=self._profile_params(),
                json=payload,
            ) as resp:
                return await self._parse_json_response(resp, endpoint="voice-live/release")
        except aiohttp.ClientError as exc:
            safe_detail = sanitize_sensitive_text(str(exc), self._config.hermes_session_token)
            raise HermesRpcError(f"Failed to release voice-live session: {safe_detail}") from None

    async def update_gpt_live_voice(self, voice: str) -> dict[str, Any]:
        """Update ``voice.gpt_live.voice`` on the connected Hermes profile via ``PUT /api/config``."""
        normalized = normalize_gpt_live_voice(voice)
        session = self._ensure_http()
        url = f"{self._config.hermes_base_url}/api/config"
        payload: dict[str, Any] = {
            "config": {
                "voice": {
                    "gpt_live": {
                        "voice": normalized,
                    }
                }
            }
        }
        if self._config.hermes_profile:
            payload["profile"] = self._config.hermes_profile
        try:
            async with session.put(
                url,
                headers=self._rest_headers(),
                params=self._profile_params(),
                json=payload,
            ) as resp:
                return await self._parse_json_response(resp, endpoint="config")
        except aiohttp.ClientError as exc:
            safe_detail = sanitize_sensitive_text(str(exc), self._config.hermes_session_token)
            raise HermesRpcError(f"Failed to update Hermes voice config: {safe_detail}") from None

    async def _parse_json_response(
        self,
        resp: aiohttp.ClientResponse,
        *,
        endpoint: str,
    ) -> dict[str, Any]:
        text = await resp.text()
        if resp.status >= 400:
            safe_body = sanitize_sensitive_text(text, self._config.hermes_session_token)
            raise HermesRpcError(
                f"Hermes REST {endpoint} returned HTTP {resp.status}: {safe_body}",
                code=resp.status,
            )
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise HermesRpcError(
                f"Hermes REST {endpoint} returned invalid JSON: {exc}",
                code=resp.status,
            ) from exc
        if not isinstance(parsed, dict):
            raise HermesRpcError(
                f"Hermes REST {endpoint} returned non-object JSON",
                code=resp.status,
            )
        return parsed

    async def connect(self) -> dict[str, Any]:
        """Connect to ``WS /api/ws?token=<token>``, await ``gateway.ready``, and declare capabilities."""
        if self.is_ws_connected and self._ready_payload is not None:
            return self._ready_payload

        async with self._connect_lock:
            if self.is_ws_connected and self._ready_payload is not None:
                return self._ready_payload
            return await self._connect_locked()

    async def _connect_locked(self) -> dict[str, Any]:
        session = self._ensure_http()
        params: dict[str, str] = {}
        if self._config.hermes_session_token:
            params["token"] = self._config.hermes_session_token
        if self._config.hermes_profile:
            params["profile"] = self._config.hermes_profile
        query = f"?{urlencode(params)}" if params else ""
        ws_url = f"{self._config.hermes_ws_base_url}/api/ws{query}"

        self._ready_event.clear()
        self._ready_payload = None
        self._ws_closed_error = None

        try:
            self._ws = await session.ws_connect(ws_url, heartbeat=30.0)
        except aiohttp.WSServerHandshakeError as exc:
            safe_reason = sanitize_sensitive_text(
                str(exc.message or ""), self._config.hermes_session_token
            )
            detail = f"HTTP {exc.status}: {safe_reason}" if safe_reason else f"HTTP {exc.status}"
            raise HermesRpcError(
                f"Failed to connect to Hermes WebSocket ({detail})",
                code=exc.status,
            ) from None
        except aiohttp.ClientError as exc:
            safe_detail = sanitize_sensitive_text(str(exc), self._config.hermes_session_token)
            raise HermesRpcError(
                f"Failed to connect to Hermes WebSocket: {safe_detail}"
            ) from None

        ws = self._ws
        self._reader_task = asyncio.create_task(self._reader_loop(ws), name="hermes-ws-reader")
        try:
            try:
                await asyncio.wait_for(self._ready_event.wait(), timeout=self._connect_timeout_s)
            except TimeoutError as exc:
                raise HermesRpcError("Timed out waiting for Hermes gateway.ready") from exc

            if self._ws_closed_error is not None:
                err = self._ws_closed_error
                safe_err = sanitize_sensitive_text(str(err), self._config.hermes_session_token)
                raise HermesRpcError(f"Hermes WebSocket closed before ready: {safe_err}") from None

            await self.request("client.capabilities", {"server_requests": True})
            return self._ready_payload or {}
        except BaseException:
            await self._close_ws()
            raise

    async def close(self) -> None:
        """Close the WebSocket and HTTP client session cleanly."""
        await self._close_ws()
        if self._background_tasks:
            tasks = list(self._background_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._background_tasks.clear()
        if self._http is not None and not self._http.closed:
            await self._http.close()
        self._http = None

    async def _close_ws(self) -> None:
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
        self._fail_pending_rpcs(HermesRpcError("Hermes WebSocket connection closed"))

    def _fail_pending_rpcs(self, error: Exception) -> None:
        for future in list(self._pending_rpcs.values()):
            if not future.done():
                future.set_exception(error)
        self._pending_rpcs.clear()

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Send a JSON-RPC 2.0 request over ``/api/ws`` and await its result."""
        if self._ws is None or self._ws.closed:
            raise HermesRpcError(f"Cannot call {method}: Hermes WebSocket is not connected")

        self._next_rpc_id += 1
        rpc_id = str(self._next_rpc_id)
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_rpcs[rpc_id] = future

        envelope: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": method,
            "params": params if params is not None else {},
        }
        try:
            await self._ws.send_str(json.dumps(envelope, ensure_ascii=False))
            result = await asyncio.wait_for(
                future,
                timeout=timeout_s if timeout_s is not None else self._request_timeout_s,
            )
        except BaseException:
            self._pending_rpcs.pop(rpc_id, None)
            raise
        return result

    def _record_subscription(self, result: dict[str, Any]) -> None:
        sub_id = result.get("subscription_id")
        if not isinstance(sub_id, str) or not sub_id:
            return
        for key in ("session_id", "stored_session_id"):
            sid = result.get(key)
            if isinstance(sid, str) and sid:
                self._subscriptions[sid] = sub_id

    async def session_create(
        self,
        *,
        profile: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        _ = metadata  # Hermes 1.0.8 session.create rejects unknown keys; room context travels in voice_context.
        params: dict[str, Any] = {}
        effective_profile = profile if profile is not None else self._config.hermes_profile
        if effective_profile is not None:
            params["profile"] = effective_profile
        result = await self.request("session.create", params)
        self._record_subscription(result)
        return result

    async def session_resume(
        self,
        stored_session_id: str,
        *,
        profile: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"session_id": stored_session_id}
        effective_profile = profile if profile is not None else self._config.hermes_profile
        if effective_profile is not None:
            params["profile"] = effective_profile
        result = await self.request("session.resume", params)
        self._record_subscription(result)
        return result

    async def session_detach(
        self,
        session_id: str,
        *,
        subscription_id: str | None = None,
        end_reason: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"session_id": session_id}
        effective_sub = subscription_id or self._subscriptions.get(session_id)
        if effective_sub is not None:
            params["subscription_id"] = effective_sub
        if end_reason is not None:
            params["end_reason"] = end_reason
        result = await self.request("session.detach", params)
        self._subscriptions.pop(session_id, None)
        return result

    async def prompt_submit(
        self,
        session_id: str,
        text: str,
        *,
        surface: str = "voice-live",
        voice_context: str | None = None,
        interrupted: bool = False,
        metadata: dict[str, Any] | None = None,
        submission_id: str | None = None,
    ) -> dict[str, Any]:
        effective_voice_context = voice_context
        if effective_voice_context is None and metadata:
            parts = [f"{k}: {v}" for k, v in metadata.items() if v is not None]
            if parts:
                effective_voice_context = " | ".join(parts)
        params: dict[str, Any] = {
            "session_id": session_id,
            "submission_id": submission_id or uuid.uuid4().hex,
            "text": text,
            "surface": surface,
            "interrupted": interrupted,
        }
        if effective_voice_context is not None:
            params["voice_context"] = effective_voice_context[
                : self._config.voice_context_max_chars
            ]
        return await self.request("prompt.submit", params)

    async def session_interrupt(
        self,
        session_id: str,
        *,
        execution_generation: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"session_id": session_id}
        if execution_generation is not None:
            params["execution_generation"] = execution_generation
        return await self.request("session.interrupt", params)

    async def session_steer(
        self,
        session_id: str,
        text: str,
        *,
        execution_generation: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"session_id": session_id, "text": text}
        if execution_generation is not None:
            params["execution_generation"] = execution_generation
        return await self.request("session.steer", params)

    async def session_redirect(
        self,
        session_id: str,
        text: str,
        *,
        execution_generation: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"session_id": session_id, "text": text}
        if execution_generation is not None:
            params["execution_generation"] = execution_generation
        return await self.request("session.redirect", params)

    async def approval_respond(
        self,
        request_id: str,
        approved: bool,
        *,
        session_id: str | None = None,
        reason: str | None = None,
        execution_generation: int | None = None,
        choice: str | None = None,
    ) -> dict[str, Any]:
        if execution_generation is not None and session_id is not None:
            effective_choice = choice
            if effective_choice is None:
                if reason in ("once", "session", "always", "deny"):
                    effective_choice = reason
                else:
                    effective_choice = "once" if approved else "deny"
            params: dict[str, Any] = {
                "session_id": session_id,
                "execution_generation": execution_generation,
                "prompt_id": request_id,
                "choice": effective_choice,
            }
            return await self.request("approval.respond", params)
        params = {"request_id": request_id, "approved": approved}
        if session_id is not None:
            params["session_id"] = session_id
        if reason is not None:
            params["reason"] = reason
        return await self.request("approval.respond", params)

    async def clarify_respond(
        self,
        request_id: str,
        response: str,
        *,
        session_id: str | None = None,
        execution_generation: int | None = None,
    ) -> dict[str, Any]:
        if execution_generation is not None and session_id is not None:
            params: dict[str, Any] = {
                "session_id": session_id,
                "execution_generation": execution_generation,
                "prompt_id": request_id,
                "answer": response,
            }
            return await self.request("clarify.respond", params)
        params = {"request_id": request_id, "response": response}
        if session_id is not None:
            params["session_id"] = session_id
        return await self.request("clarify.respond", params)

    async def llm_oneshot(
        self,
        prompt: str,
        *,
        system: str | None = None,
        response_format: dict[str, Any] | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> dict[str, Any]:
        _ = response_format  # Hermes 1.0.8 llm.oneshot uses strict _FIELDS allow-list.
        params: dict[str, Any] = {
            "instructions": system or "",
            "input": prompt,
        }
        if self._config.hermes_profile is not None:
            params["profile"] = self._config.hermes_profile
        if max_tokens is not None:
            params["max_tokens"] = max_tokens
        if temperature is not None:
            params["temperature"] = temperature
        return await self.request("llm.oneshot", params)

    def on_event(self, callback: EventCallback) -> Callable[[], None]:
        """Register a listener for streaming Hermes notifications."""
        self._event_callbacks.append(callback)

        def _unsubscribe() -> None:
            if callback in self._event_callbacks:
                self._event_callbacks.remove(callback)

        return _unsubscribe

    @asynccontextmanager
    async def subscribe_events(
        self,
        *,
        session_id: str | None = None,
    ) -> AsyncIterator[asyncio.Queue[HermesEvent]]:
        """Subscribe to Hermes streaming events as an async queue."""
        queue: asyncio.Queue[HermesEvent] = asyncio.Queue()
        entry = (session_id, queue)
        self._event_queues.append(entry)
        try:
            yield queue
        finally:
            if entry in self._event_queues:
                self._event_queues.remove(entry)

    def on_server_request(
        self,
        method: str,
        handler: ServerRequestHandler,
    ) -> Callable[[], None]:
        """Register an async handler for server->client requests (``approval`` / ``clarify``)."""
        self._server_request_handlers[method] = handler

        def _unregister() -> None:
            if self._server_request_handlers.get(method) is handler:
                del self._server_request_handlers[method]

        return _unregister

    @asynccontextmanager
    async def subscribe_server_requests(
        self,
    ) -> AsyncIterator[asyncio.Queue[HermesServerRequest]]:
        """Subscribe to incoming server->client requests (``approval``, ``clarify``)."""
        queue: asyncio.Queue[HermesServerRequest] = asyncio.Queue()
        self._server_request_queues.append(queue)
        try:
            yield queue
        finally:
            if queue in self._server_request_queues:
                self._server_request_queues.remove(queue)

    async def _reader_loop(self, ws: aiohttp.ClientWebSocketResponse | None = None) -> None:
        ws = ws or self._ws
        if ws is None:
            return
        try:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    await self._handle_ws_text(msg.data)
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                    break
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    if self._ws is ws:
                        self._ws_closed_error = ws.exception() or HermesRpcError("WebSocket error")
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._ws is ws:
                self._ws_closed_error = exc
        finally:
            if self._ws is not ws:
                return
            if not self._ready_event.is_set():
                if self._ws_closed_error is None:
                    self._ws_closed_error = HermesRpcError("WebSocket closed before gateway.ready")
                self._ready_event.set()
            disconnect_err = (
                self._ws_closed_error or HermesRpcError("Hermes WebSocket disconnected")
            )
            self._fail_pending_rpcs(disconnect_err)
            reason = sanitize_sensitive_text(
                str(disconnect_err), self._config.hermes_session_token
            )
            disconnect_event = HermesEvent(
                method="gateway.disconnected",
                params={"reason": reason},
                session_id=None,
            )
            for _filter_session_id, queue in list(self._event_queues):
                queue.put_nowait(disconnect_event)

    async def _handle_ws_text(self, raw: str) -> None:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(data, dict):
            return

        has_id = "id" in data and data["id"] is not None
        method = data.get("method")

        # 1. Response to a client-initiated JSON-RPC request.
        if has_id and not isinstance(method, str):
            rpc_id = str(data["id"])
            future = self._pending_rpcs.pop(rpc_id, None)
            if future is not None and not future.done():
                if "error" in data and data["error"] is not None:
                    err = data["error"]
                    if isinstance(err, dict):
                        future.set_exception(
                            HermesRpcError(
                                str(err.get("message") or "Hermes RPC error"),
                                code=err.get("code"),
                                data=err.get("data"),
                            )
                        )
                    else:
                        future.set_exception(HermesRpcError(str(err)))
                else:
                    result = data.get("result")
                    future.set_result(result if isinstance(result, dict) else {"value": result})
            return

        if not isinstance(method, str):
            return

        params = data.get("params")
        params_dict = params if isinstance(params, dict) else {}

        # Unwrap Hermes 1.0.8 canonical event envelope:
        # {"jsonrpc": "2.0", "method": "event", "params": {"type": "...", "session_id": "...", "payload": {...}}}
        if method == "event" and isinstance(params_dict.get("type"), str):
            event_type = params_dict["type"]
            raw_payload = params_dict.get("payload")
            unwrapped = dict(raw_payload) if isinstance(raw_payload, dict) else {}
            for meta_key in ("session_id", "execution_generation", "sequence", "prompt_id", "request_id"):
                meta_val = params_dict.get(meta_key)
                if meta_val not in (None, "") and meta_key not in unwrapped:
                    unwrapped[meta_key] = meta_val
            method = event_type
            params_dict = unwrapped

        # 2. gateway.ready handshake notification.
        if method == "gateway.ready":
            self._ready_payload = params_dict
            self._ready_event.set()
            return

        # 3. Server->client interactive request (approval / clarify, either direct or *.request event).
        if method in ("approval.request", "clarify.request"):
            normalized_method = "approval" if method == "approval.request" else "clarify"
            session_id = (
                params_dict.get("session_id")
                if isinstance(params_dict.get("session_id"), str) and params_dict.get("session_id")
                else None
            )
            request_id = (
                params_dict.get("prompt_id")
                if isinstance(params_dict.get("prompt_id"), str)
                else (
                    params_dict.get("request_id")
                    if isinstance(params_dict.get("request_id"), str)
                    else None
                )
            )
            req = HermesServerRequest(
                method=normalized_method,
                params=params_dict,
                rpc_id=None,
                request_id=request_id,
                session_id=session_id,
            )
            self._dispatch_server_request(req)
            return

        if method in SERVER_REQUEST_METHODS or has_id:
            session_id = (
                params_dict.get("session_id")
                if isinstance(params_dict.get("session_id"), str)
                else None
            )
            request_id = (
                params_dict.get("prompt_id")
                if isinstance(params_dict.get("prompt_id"), str)
                else (
                    params_dict.get("request_id")
                    if isinstance(params_dict.get("request_id"), str)
                    else (str(data["id"]) if has_id else None)
                )
            )
            req = HermesServerRequest(
                method=method,
                params=params_dict,
                rpc_id=data.get("id") if has_id else None,
                request_id=request_id,
                session_id=session_id,
            )
            self._dispatch_server_request(req)
            return

        # 4. Streaming notification event.
        session_id = (
            params_dict.get("session_id")
            if isinstance(params_dict.get("session_id"), str)
            else None
        )
        event = HermesEvent(method=method, params=params_dict, session_id=session_id)
        await self._dispatch_event(event)

    async def _dispatch_event(self, event: HermesEvent) -> None:
        for filter_session_id, queue in list(self._event_queues):
            if filter_session_id is None or filter_session_id == event.session_id:
                queue.put_nowait(event)

        for callback in list(self._event_callbacks):
            result = callback(event)
            if asyncio.iscoroutine(result):
                await result

    def _dispatch_server_request(self, request: HermesServerRequest) -> None:
        for queue in list(self._server_request_queues):
            queue.put_nowait(request)

        handler = self._server_request_handlers.get(request.method)
        if handler is None:
            return

        task = asyncio.create_task(
            self._run_server_request_handler(request, handler),
            name=f"hermes-server-request-{request.method}",
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _run_server_request_handler(
        self,
        request: HermesServerRequest,
        handler: ServerRequestHandler,
    ) -> None:
        result = await handler(request)
        if result is not None and request.rpc_id is not None and self._ws and not self._ws.closed:
            reply = {
                "jsonrpc": "2.0",
                "id": request.rpc_id,
                "result": result,
            }
            await self._ws.send_str(json.dumps(reply, ensure_ascii=False))
