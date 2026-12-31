"""In-process fake Hermes Gateway HTTP/WS server for offline protocol-seam tests."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from aiohttp import WSMsgType, web

from tests.harness.webrtc_peer import LoopbackGptLivePeer


@dataclass
class RecordedSessionRequest:
    """Captured ``POST /api/audio/voice-live/session`` payload for test assertions."""

    sdp: str
    history: list[dict[str, Any]] | None
    profile: str | None
    raw_body: dict[str, Any]


@dataclass
class FakeSessionState:
    """In-memory Hermes session state supporting create/resume/detach and prompts."""

    session_id: str
    stored_session_id: str
    profile: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    detached: bool = False
    execution_generation: int = 0
    prompts: list[dict[str, Any]] = field(default_factory=list)


PromptBehavior = Callable[
    ["FakeHermesServer", web.WebSocketResponse, FakeSessionState, dict[str, Any]],
    Awaitable[None],
]
OneshotBehavior = Callable[[dict[str, Any]], dict[str, Any]]


def default_subscription_status() -> dict[str, Any]:
    """Return a valid ChatGPT-subscription-only ``/api/audio/voice-live/status`` payload."""
    return {
        "engines": {
            "gpt-live": {
                "available": True,
                "auth": "subscription",
                "source": "ChatGPT subscription",
                "credentials": {"kind": "subscription", "present": True},
                "model": "gpt-live-1.1-codex",
                "voice": "sol",
            }
        }
    }


class FakeHermesServer:
    """In-process fake Hermes Gateway serving ``/api/audio/voice-live/*`` and ``/api/ws``."""

    def __init__(
        self,
        *,
        token: str = "test-session-token",
        transcript_fragments: list[str] | None = None,
        auto_trigger_delegation: bool = True,
    ) -> None:
        self.token = token
        self.transcript_fragments = transcript_fragments
        self.auto_trigger_delegation = auto_trigger_delegation

        # Configurable server behavior / fault injection.
        self.voice_live_status: dict[str, Any] = default_subscription_status()
        self.session_protocol: str | None = "frameless_bidi"
        self.session_extra_fields: dict[str, Any] = {}
        self.session_response_override: dict[str, Any] | None = None
        self.prompt_behavior: PromptBehavior | None = None
        self.oneshot_behavior: OneshotBehavior | None = None
        self.default_reply_template: str = "Hermes confirms: {prompt}"

        # Recorded traffic for assertions.
        self.status_requests: list[dict[str, Any]] = []
        self.session_requests: list[RecordedSessionRequest] = []
        self.release_requests: list[dict[str, Any]] = []
        self.config_updates: list[dict[str, Any]] = []
        self.config_update_error: tuple[int, str] | None = None
        self.ws_capabilities: list[dict[str, Any]] = []
        self.ws_rpc_calls: list[tuple[str, dict[str, Any]]] = []
        self.submitted_prompts: list[dict[str, Any]] = []
        self.control_calls: list[tuple[str, dict[str, Any]]] = []
        self.approval_responses: list[dict[str, Any]] = []
        self.clarify_responses: list[dict[str, Any]] = []
        self.oneshot_calls: list[dict[str, Any]] = []

        self.sessions: dict[str, FakeSessionState] = {}
        self.peers: list[LoopbackGptLivePeer] = []
        self._pending_server_requests: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._ws_connections: set[web.WebSocketResponse] = set()
        self._background_tasks: set[asyncio.Task[None]] = set()

        self._app = web.Application()
        self._app.router.add_get("/api/audio/voice-live/status", self._handle_status)
        self._app.router.add_post("/api/audio/voice-live/session", self._handle_session)
        self._app.router.add_post("/api/audio/voice-live/release", self._handle_release)
        self._app.router.add_put("/api/config", self._handle_config_put)
        self._app.router.add_get("/api/ws", self._handle_ws)

        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self.port: int = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def last_peer(self) -> LoopbackGptLivePeer | None:
        return self.peers[-1] if self.peers else None

    async def __aenter__(self) -> FakeHermesServer:
        await self.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def start(self) -> None:
        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await self._site.start()
        sockets = self._site._server.sockets  # type: ignore[union-attr]
        self.port = int(sockets[0].getsockname()[1])

    async def close(self) -> None:
        for task in list(self._background_tasks):
            task.cancel()
        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
        self._background_tasks.clear()

        for peer in list(self.peers):
            await peer.close()

        for ws in list(self._ws_connections):
            if not ws.closed:
                await ws.close()
        self._ws_connections.clear()

        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    def _check_rest_auth(self, request: web.Request) -> bool:
        return request.headers.get("Authorization") == f"Bearer {self.token}"

    async def _handle_status(self, request: web.Request) -> web.Response:
        if not self._check_rest_auth(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        self.status_requests.append({"profile": request.query.get("profile")})
        return web.json_response(self.voice_live_status)

    async def _handle_config_put(self, request: web.Request) -> web.Response:
        if not self._check_rest_auth(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        body = await request.json()
        self.config_updates.append(
            {
                "profile": request.query.get("profile"),
                "body": dict(body) if isinstance(body, dict) else body,
            }
        )
        if self.config_update_error is not None:
            status, detail = self.config_update_error
            return web.json_response({"detail": detail}, status=status)
        cfg = body.get("config") if isinstance(body, dict) else None
        if isinstance(cfg, dict):
            voice_cfg = cfg.get("voice")
            if isinstance(voice_cfg, dict):
                gpt_live_cfg = voice_cfg.get("gpt_live")
                if isinstance(gpt_live_cfg, dict) and isinstance(gpt_live_cfg.get("voice"), str):
                    engines = self.voice_live_status.setdefault("engines", {})
                    gpt_live = engines.setdefault("gpt-live", {})
                    gpt_live["voice"] = gpt_live_cfg["voice"]
        return web.json_response({"ok": True})

    async def _handle_session(self, request: web.Request) -> web.Response:
        if not self._check_rest_auth(request):
            return web.json_response({"error": "unauthorized"}, status=401)

        body = await request.json()
        sdp_offer = body.get("sdp", "")
        history = body.get("history")
        self.session_requests.append(
            RecordedSessionRequest(
                sdp=sdp_offer,
                history=history if isinstance(history, list) else None,
                profile=request.query.get("profile"),
                raw_body=dict(body),
            )
        )

        if self.session_response_override is not None:
            return web.json_response(self.session_response_override)

        peer_wire = "frameless_bidi" if self.session_protocol == "frameless_bidi" else "live"
        peer = LoopbackGptLivePeer(
            transcript_fragments=self.transcript_fragments,
            auto_trigger_delegation=self.auto_trigger_delegation,
            wire_protocol=peer_wire,
        )
        self.peers.append(peer)
        sdp_answer = await peer.accept_offer(sdp_offer)

        payload: dict[str, Any] = {
            "ok": True,
            "session": {"id": peer.session_id},
            "transport": {"type": "webrtc", "sdp": sdp_answer},
            "engine": "gpt-live",
            "greeting": "Hello, I am Hermes.",
        }
        if self.session_protocol is not None:
            payload["protocol"] = self.session_protocol
        payload.update(self.session_extra_fields)
        return web.json_response(payload)

    async def _handle_release(self, request: web.Request) -> web.Response:
        if not self._check_rest_auth(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        body = await request.json()
        self.release_requests.append(
            {
                "profile": request.query.get("profile"),
                "body": dict(body) if isinstance(body, dict) else body,
            }
        )
        return web.json_response({"ok": True, "outcome": "confirmed", "usage": None})

    async def _handle_ws(self, request: web.Request) -> web.StreamResponse:
        if request.query.get("token") != self.token:
            return web.json_response({"error": "unauthorized"}, status=401)

        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self._ws_connections.add(ws)

        await self.send_ws_notification(
            ws,
            "gateway.ready",
            {
                "version": "hermes-fake-1.0",
                "profile": request.query.get("profile"),
                "capabilities": {"server_requests": True},
            },
        )

        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    await self._dispatch_ws_message(ws, msg.data)
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                    break
        finally:
            self._ws_connections.discard(ws)
        return ws

    async def send_ws_notification(
        self,
        ws: web.WebSocketResponse,
        method: str,
        params: dict[str, Any],
    ) -> None:
        if ws.closed:
            return
        await ws.send_str(
            json.dumps(
                {"jsonrpc": "2.0", "method": method, "params": params},
                ensure_ascii=False,
            )
        )

    async def send_server_request(
        self,
        ws: web.WebSocketResponse,
        method: str,
        params: dict[str, Any],
        *,
        timeout_s: float = 10.0,
    ) -> dict[str, Any]:
        """Send an interactive ``approval`` or ``clarify`` server->client request and await resolution."""
        request_id = str(params.get("request_id") or f"req_{uuid.uuid4().hex[:8]}")
        params = dict(params, request_id=request_id)
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_server_requests[request_id] = future

        rpc_id = f"srv_{request_id}"
        await ws.send_str(
            json.dumps(
                {"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params},
                ensure_ascii=False,
            )
        )
        try:
            return await asyncio.wait_for(future, timeout=timeout_s)
        finally:
            self._pending_server_requests.pop(request_id, None)

    async def _dispatch_ws_message(self, ws: web.WebSocketResponse, raw: str) -> None:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return

        # Handle direct JSON-RPC reply to a server->client request.
        if "method" not in data and "id" in data:
            rpc_id = str(data["id"])
            req_id = rpc_id[4:] if rpc_id.startswith("srv_") else rpc_id
            fut = self._pending_server_requests.get(req_id)
            if fut is not None and not fut.done():
                fut.set_result(dict(data.get("result") or {}))
            return

        rpc_id = data.get("id")
        method = str(data.get("method", ""))
        params = data.get("params") if isinstance(data.get("params"), dict) else {}
        self.ws_rpc_calls.append((method, dict(params)))

        try:
            result = await self._handle_rpc(ws, method, params)
            if rpc_id is not None:
                await ws.send_str(
                    json.dumps(
                        {"jsonrpc": "2.0", "id": rpc_id, "result": result},
                        ensure_ascii=False,
                    )
                )
        except Exception as exc:
            if rpc_id is not None:
                await ws.send_str(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "error": {"code": -32000, "message": str(exc)},
                        },
                        ensure_ascii=False,
                    )
                )

    async def _handle_rpc(
        self,
        ws: web.WebSocketResponse,
        method: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        if method == "client.capabilities":
            self.ws_capabilities.append(dict(params))
            return {"ok": True, "server_requests": bool(params.get("server_requests"))}

        if method == "session.create":
            sid = f"hermes_sess_{uuid.uuid4().hex[:8]}"
            sub_id = f"sub_{uuid.uuid4().hex[:8]}"
            state = FakeSessionState(
                session_id=sid,
                stored_session_id=sid,
                profile=params.get("profile"),
                metadata=dict(params.get("metadata") or {}),
            )
            self.sessions[sid] = state
            return {
                "session_id": sid,
                "stored_session_id": sid,
                "subscription_id": sub_id,
                "created": True,
            }

        if method == "session.resume":
            stored_id = str(params.get("session_id") or params.get("stored_session_id") or "")
            state = self.sessions.get(stored_id)
            if state is None:
                raise ValueError(f"Unknown stored_session_id: {stored_id}")
            state.detached = False
            return {
                "session_id": state.session_id,
                "stored_session_id": state.stored_session_id,
                "subscription_id": f"sub_{uuid.uuid4().hex[:8]}",
                "resumed": True,
                "prompt_count": len(state.prompts),
            }

        if method == "session.detach":
            sid = str(params.get("session_id", ""))
            state = self.sessions.get(sid)
            if state is None:
                raise ValueError(f"Unknown session_id: {sid}")
            state.detached = True
            return {"session_id": sid, "detached": True}

        if method == "prompt.submit":
            sid = str(params.get("session_id", ""))
            state = self.sessions.get(sid)
            if state is None:
                raise ValueError(f"Unknown session_id: {sid}")
            state.execution_generation += 1
            record = dict(params, execution_generation=state.execution_generation)
            state.prompts.append(record)
            self.submitted_prompts.append(record)

            task = asyncio.create_task(self._run_prompt_turn(ws, state, record))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            return {
                "accepted": True,
                "session_id": sid,
                "execution_generation": state.execution_generation,
            }

        if method in ("session.interrupt", "session.steer", "session.redirect"):
            self.control_calls.append((method, dict(params)))
            sid = str(params.get("session_id", ""))
            state = self.sessions.get(sid)
            if state is None:
                raise ValueError(f"Unknown session_id: {sid}")
            return {
                "ok": True,
                "session_id": sid,
                "execution_generation": state.execution_generation,
            }

        if method == "approval.respond":
            self.approval_responses.append(dict(params))
            req_id = str(params.get("prompt_id") or params.get("request_id") or "")
            fut = self._pending_server_requests.get(req_id)
            if fut is not None and not fut.done():
                fut.set_result(dict(params))
            return {"ok": True, "request_id": req_id}

        if method == "clarify.respond":
            self.clarify_responses.append(dict(params))
            req_id = str(params.get("prompt_id") or params.get("request_id") or "")
            fut = self._pending_server_requests.get(req_id)
            if fut is not None and not fut.done():
                fut.set_result(dict(params))
            return {"ok": True, "request_id": req_id}

        if method == "llm.oneshot":
            self.oneshot_calls.append(dict(params))
            if self.oneshot_behavior is not None:
                return self.oneshot_behavior(params)
            text_in = params.get("input") or params.get("prompt") or ""
            return {"text": f"oneshot:{text_in}"}

        raise ValueError(f"Unsupported RPC method: {method}")

    async def _run_prompt_turn(
        self,
        ws: web.WebSocketResponse,
        state: FakeSessionState,
        prompt_record: dict[str, Any],
    ) -> None:
        if self.prompt_behavior is not None:
            await self.prompt_behavior(self, ws, state, prompt_record)
            return

        sid = state.session_id
        prompt_text = str(prompt_record.get("text", ""))
        reply = self.default_reply_template.format(prompt=prompt_text)

        await self.send_ws_notification(ws, "status.update", {"session_id": sid, "status": "thinking"})
        await self.send_ws_notification(ws, "message.start", {"session_id": sid})
        mid = max(1, len(reply) // 2)
        await self.send_ws_notification(ws, "message.delta", {"session_id": sid, "delta": reply[:mid]})
        await self.send_ws_notification(ws, "message.delta", {"session_id": sid, "delta": reply[mid:]})
        await self.send_ws_notification(ws, "message.complete", {"session_id": sid, "text": reply})
