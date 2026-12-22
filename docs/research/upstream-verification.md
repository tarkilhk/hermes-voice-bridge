# Upstream Hermes & Community Verification (Milestone 1)

Primary-source technical audit conducted on 2026-12-22 against:

- `NousResearch/hermes-agent` commit `b1645bc40fa632d9a2abc3f683c8be608e53487f` (2026-12-21)
- Upstream PRs & Issues: [#169089](https://github.com/NousResearch/hermes-agent/pull/169089) (merged 2026-12-13), [#172944](https://github.com/NousResearch/hermes-agent/pull/172944) (open), [#148597](https://github.com/NousResearch/hermes-agent/issues/148597) (open), [#171290](https://github.com/NousResearch/hermes-agent/issues/171290) (open)
- `TheSmokeDev/hermes-talk` commit `6772e9b102d60059aa703ba4b25effb7f73a6ddc` (2026-11-28, MIT)
- `andyching168/echo-dots-2-hermes` commit `d36b19c39e53e9e221668d415a9b19581519d792` (2026-10-07, no LICENSE file)

No live credentials were accessed and no provider calls were made during this audit.

---

## 1. Native GPT-Live Subscription Authentication

**Verified in source** (`speech/voice/live.py`, `speech/voice/live_auth.py`, `speech/voice/live_engines.py`):

- `voice.gpt_live.auth` supports four values: `auto` (default), `subscription`, `api_key`, and `nous`.
  - Under `auto`, Hermes orders credentials `(subscription, api_key, nous)` and **moves on to the next credential on any refusal, 429 quota error, server error, or network error** (`live_auth.py:68-73, 280-285`).
  - Under `subscription`, `_ORDER[AUTH_SUBSCRIPTION]` contains only `(KIND_SUBSCRIPTION,)` and `_moves_on("subscription")` returns `False` (`live_auth.py:70, 285`). Hermes never falls back to `OPENAI_API_KEY` or Nous credits.
- Subscription credentials come from the profile's `openai-codex` OAuth sign-in (`auth_codex.resolve_codex_runtime_credentials()`, `live.py:132-147`). Credentials stay inside Hermes and are never returned to HTTP clients.
- `GET /api/audio/voice-live/status` runs `resolve_voice_live_status()` (`live_engines.py:109-133`, `live.py:254-267`) in read-only mode (no token refresh) and returns non-secret fields per engine: `available`, `auth`, `source` (`"ChatGPT subscription"`), `credentials`, `model`, and `voice`.
- **Bridge defense-in-depth requirement:** Before every call, the bridge must query `GET /api/audio/voice-live/status` and fail closed unless `engines["gpt-live"].auth == "subscription"`, `source == "ChatGPT subscription"`, and `available is True`. After `POST /api/audio/voice-live/session`, it must also reject any response containing `auth_fallback` or `protocol != "frameless_bidi"`.

## 2. WebRTC Negotiation & `frameless_bidi` Wire Protocol

**Verified in source** (`speech/voice/live.py:95-108, 285-327`, `apps/desktop/src/lib/voice-live.ts`, `apps/desktop/src/lib/voice-live-wire.ts`):

- **Subscription SDP exchange (`_chatgpt_call`, `live.py:301-326`):**
  - Posts `{"sdp": sdp_offer, "session": session}` to `POST {codex_base_url}/realtime/calls?intent=quicksilver&architecture=avas` with `codex_cloudflare_headers(...)`, `Authorization: Bearer ...`, `OpenAI-Alpha: quicksilver=v2`, `session-id`, `thread-id`, and `x-session-id`.
  - Fixed model: `gpt-live-1.1-codex` (`CHATGPT_LIVE_MODEL`).
  - Voice catalog is Codex-specific (`sol`, `arbor`, `breeze`, `cove`, `ember`, `juniper`, `maple`, `spruce`, `vale`); API voices like `cedar` are stripped so ChatGPT uses its default voice (`live.py:99, 239-242, 305-309`).
  - `history` passed in `POST /api/audio/voice-live/session` is moved from `session["input"]` to `session["initial_items"]` (`live.py:296-297, 310-311`).
  - Returns `{"ok": true, "session": {"id": ...}, "transport": {"type": "webrtc", "sdp": answer}, "protocol": "frameless_bidi", "engine": "gpt-live", "greeting": ...}`.
  - Note: SDP offer must be preserved byte-exact including trailing CRLF (`hermes_cli/web_routers/audio.py:210-211`).
- **DataChannel (`oai-events`) dialect (`apps/desktop/src/lib/voice-live-wire.ts`, merged in PR #169089):**
  - The subscription endpoint rejects Live API `session.*.append` events with `invalid_value`.
  - **Inbound (server -> client):**
    - `session.started`
    - `input_transcript.added` (`{item: {text}, start_ms, end_ms}`) -> user transcript delta
    - `output_transcript.added` (`{item: {text}, start_ms, end_ms}`) -> assistant transcript delta
    - `delegation.created` (`{item: {id, type: "delegation", target: "client"}}`) -> client delegation trigger (**carries no prompt text**; client must extract user words from `input_transcript.added` fragments)
    - `error`, `session.closed`
  - **Outbound (client -> server):**
    - Spoken answer (`session.commentary.append` equivalent): `delegation.context.append` (`{delegation_item_id, channel: "speakable", content: [{type: "input_text", text}]}`), or `session.context.append` when `delegation_id` is absent.
    - Quiet task status / progress prompt (`session.thinking.append` / `session.instructions.append` equivalent): same event on `channel: "commentary"`.
    - **Per-frame cap:** Every append payload must be UTF-8-chunked to **<= 500 bytes** (`FRAMELESS_APPEND_MAX_BYTES = 500`, `voice-live-wire.ts:18, 38-71`).
    - Mute/unmute: `input_audio.pause` / `input_audio.resume`.
    - Close: `session.close`.
- **Upstream PR #172944 (open, unmerged as of 2026-12-22):**
  - Live subscription calls reported in PR #172944 show `gpt-live-1.1-codex` ignores `session.instructions` and rejects `session.update` with `immutable_field_update`, causing GPT-Live to identify as "ChatGPT" instead of Hermes (delegation still works).
  - PR #172944 fixes this by prepending the persona as the first `developer` message in `initial_items`.
  - **Zero-patch mitigation:** Because `POST /api/audio/voice-live/session` forwards `payload.history` into `session["initial_items"]` unmodified (`web_models.py:296`, `live.py:310-311`), the bridge can prepend a `{"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "..."}]}` item when opening a session if testing confirms the target Hermes version lacks PR #172944.

## 3. Client-Side Delegation, Floor Control & Approvals

**Verified in source** (`apps/desktop/src/lib/voice-live.ts`, `voice-live-utterance-hold.ts`, `voice-live-floor.ts`, `use-voice-live-conversation.ts`, `speech/voice/live_policy.py`):

- **No VAD events and no delegation prompt text:** GPT-Live emits neither `speech_started` nor a prompt string inside `delegation.created`. Clients assemble the prompt from `input_transcript.added` fragments, hold delegations for ~1.5 s (`DELEGATION_SETTLE_MS`) when the user is still speaking so mid-sentence pauses do not split a request, recover promised-but-undelegated turns (`PROMISE_RECOVERY_MS = 3000`), and treat mid-delegation user utterances without a new `delegation.created` as `aside` updates (`voice-live-utterance-hold.ts`).
- **Thinking appends trigger unprompted speech when idle (`voice-live.ts:964-974`):** Although documented as quiet, GPT-Live responds aloud to thinking appends received while idle. Desktop holds the newest tool note and delivers it only when the user starts speaking or when `ProgressCadence` fires (first at 12 s of quiet during an active delegation, then 20 s -> 40 s -> 80 s while status is unchanged; `voice-live-floor.ts:15-55`).
- **Voice-formatted Hermes turns:** Submitting `prompt.submit` with `surface: "voice-live"` and `voice_context` causes Hermes itself to prepend `VOICE_LIVE_TURN_NOTE` (plain speakable prose, no markdown/lists/URLs) and recent transcript to the model input without mutating the cached system prompt (`gateway/session_surface.py:21, 83-88`, `speech/voice/live_policy.py:93-112`).
- **Approvals and Clarify:** Over `/api/ws`, when a client advertises `client.capabilities: {server_requests: true}` after `gateway.ready`, Hermes delivers `approval` and `clarify` server->client requests (`tui_gateway/AGENTS.md:36-42`, `tui_gateway/contracts/server_requests.py`) and accepts decisions via `approval.respond` / `clarify.respond` (`gateway/session_controls.py:354`).

## 4. External Interfaces Available in Unmodified Hermes (No Desktop)

### 4.1 Gateway HTTP/WS Listener (`hermes gateway` with `webapp.enabled: true`)

**Verified in source** (`gateway/run_api.py`, `gateway/webapp_listener.py`, `hermes_cli/web_server.py`, `hermes_cli/web_routers/audio.py`, `hermes_cli/web_routers/chat_ws.py`, `plugins/dashboard_auth/session_token/__init__.py`):

- `hermes gateway` runs headlessly without Hermes Desktop and mounts the full `hermes_cli/web_server.py` ASGI app, including `_audio_routes.router` (`/api/audio/voice-live/*`) and `_chat_ws_routes.router` (`/api/ws`).
  - Note: `hermes dashboard` and `hermes serve` share the same FastAPI app and routes, but both are marked **deprecated** in `hermes_cli/subcommands/dashboard.py:20-25` in favor of `hermes gateway` (`webapp.enabled: true`).
- **Authentication for a standalone Docker container:**
  - Setting `HERMES_DASHBOARD_SESSION_TOKEN` (literal or `file:<path>`) registers the bundled `SessionTokenProvider` (`plugins/dashboard_auth/session_token/__init__.py:93-156`).
  - That single provisioned token authorizes BOTH `Authorization: Bearer <token>` on REST (`/api/audio/voice-live/status`, `/api/audio/voice-live/session`) AND `/api/ws?token=<token>` on WebSocket upgrades, on **both** gated non-loopback binds (`webapp.host: 0.0.0.0` or Docker/LAN IP) and loopback binds (`127.0.0.1` via `provisioned_session_token`, `gateway/run_api.py:130-135`, `web_server_chat.py:324-376`).
  - **Host/loopback guard (`web_server_boundary.py:151-177, 296-316`):** A `127.0.0.1`-bound listener rejects non-loopback peer IPs and non-loopback `Host` headers (e.g., `host.docker.internal`). A Docker container connecting to Hermes must either reach a non-loopback bind gated by `HERMES_DASHBOARD_SESSION_TOKEN`, or run with host networking against `127.0.0.1`.
- **Canonical `/api/ws` session, memory, and stateless LLM RPCs (`gateway/session_controls.py`, `tui_gateway/contracts/canonical_sessions.py`, `gateway/session_llm_oneshot.py`):**
  - `session.create`, `session.resume` (using durable `stored_session_id`), `session.detach`, `session.list`, `session.events.since`
  - `prompt.submit` (with `surface: "voice-live"`, `voice_context`, `interrupted`)
  - `session.interrupt`, `session.steer`, `session.redirect` (fenced by `execution_generation`)
  - `approval.respond`, `clarify.respond`
  - `llm.oneshot` (stateless completion on Hermes's configured model — no extra API keys, no transcript writes; ideal for natural-language intent interpretation of room handoffs, background returns, spoken approvals, and farewells)
  - Streaming events: `message.start`, `message.delta`, `message.complete`, `tool.start`, `tool.progress`, `tool.complete`, `status.update`.
  - **Memory / Hindsight fidelity:** Sessions created/resumed through `/api/ws` run through Hermes's native session authority and lifecycle hooks (`on_session_end`, configured memory provider including Hindsight) with zero direct Hindsight integration in the bridge.

### 4.2 OpenAI-Compatible `api_server` (`gateway/platforms/api_server.py`) — Insufficient Today

**Verified in source** (`gateway/platforms/api_server.py:59-72, 1516-1542`) and [Issue #148597](https://github.com/NousResearch/hermes-agent/issues/148597) (open):

- **Exact interface gap:** `api_server` exposes `/v1/chat/completions`, `/v1/responses`, `/api/sessions`, and `/v1/runs` under profile-scoped `Bearer API_SERVER_KEY`, but does **not** expose `/v1/voice-live/status` or `/v1/voice-live/session`, and does **not** expose `surface: "voice-live"` / `voice_context` framing or `clarify` interactive prompts.
- **Security trade-off:** Because `api_server` lacks GPT-Live signalling, an unmodified Hermes installation currently requires authenticating the bridge to the gateway HTTP/WS listener with `HERMES_DASHBOARD_SESSION_TOKEN`, which is **operator-scoped** (spans profiles and also allows dashboard endpoints such as `/api/config` and `/api/pty`). If upstream resolves #148597 (or an operator puts a narrow allowlisting reverse proxy in front of Hermes permitting only `/api/audio/voice-live/*` and `/api/ws`), the bridge can tighten its trust boundary without changing its core architecture.

## 5. Community Projects Evaluation (Reuse Assessment)

### `TheSmokeDev/hermes-talk` (`6772e9b1`, MIT license)
- **What it actually does:** A Hermes plugin running *inside* Hermes. Its `talk_live_audio.py` implements an `aiortc` `QueuedAudioStreamTrack` (20 ms paced 24 kHz mono PCM16 frames) and `PcmOutputResampler` cleanly under MIT.
- **Why it cannot be reused directly for our bridge:**
  1. Uses a **sideband WebSocket** (`negotiated.sideband_url`, `talk_live_audio.py:184-193`) and reads Codex credentials directly itself rather than calling Hermes's `POST /api/audio/voice-live/session` and using the `oai-events` WebRTC DataChannel.
  2. Latest commit (2026-11-28) predates Hermes PR #169089 (2026-12-13) and PR #172944 (2026-12-19): its subscription context injection (`_legacy_context`, `talk_live_realtime.py:211-240`) sends `session.update` with `instructions`, which OpenAI now rejects with `immutable_field_update`.
  3. Runs in-process as a Hermes plugin rather than a standalone headless container bridge.
- **Reusable pattern:** The MIT-licensed `aiortc` 20 ms PCM16 pacing / PyAV resampling pattern in `talk_live_audio.py` is small (~70 lines) and well-structured as a reference for our own `aiortc` audio track.

### `andyching168/echo-dots-2-hermes` (`d36b19c3`, **no LICENSE file**)
- **What it actually does:** Server-side `aiortc` bridge (`server/echo_gpt.py`) connecting an Echo TCP audio stream to OpenAI `/v1/live/sessions`.
- **Why it cannot be reused:**
  1. **No open-source license file** — cannot copy code into a public open-source repository.
  2. **API-key only** (`POST /v1/live/sessions`, `echo_gpt.py:460-472`), speaks only Live API `session.*` events (no `frameless_bidi`), imports internal Hermes modules directly (`from tools import voice_live` with a now-broken tuple unpack of `_resolve_credentials`), writes permanent WAV files by default (`keep_wavs=True`), and uses non-streaming `/api/sessions/{id}/chat` with no approvals or mid-turn controls.

## 6. Verification Matrix: Source vs Upstream Demo vs Offline vs Live Subscription

| Capability / Risk | Verified in upstream source? | Demonstrated upstream? | Testable offline in CI? | Requires live ChatGPT subscription test? |
|---|---|---|---|---|
| `voice.gpt_live.auth: subscription` disables fallback | Yes (`live_auth.py:70, 285`) | Yes (unit tests) | Yes (mock Hermes status/session + fail-closed guard tests) | Yes (confirm live profile never falls back on 429/refusal) |
| Gateway HTTP/WS serves `/api/audio/voice-live/*` & `/api/ws` without Desktop | Yes (`gateway/run_api.py`, `web_server.py`, `audio.py`, `chat_ws.py`) | Yes (Webapp & remote Desktop) | Yes (mock server + optional local unmodified Hermes integration) | Yes (real gateway + Docker bridge networking) |
| Headless `aiortc` WebRTC + `oai-events` `frameless_bidi` on ChatGPT subscription | Yes (`live.py:301-326`, `voice-live-wire.ts`) | Yes (PR #169089 live probe, PR #172944 live probe) | Yes (local `aiortc` loopback peer speaking `frameless_bidi`) | **Yes — highest-risk Milestone 1 experiment** |
| Persona applied on ChatGPT subscription lane (PR #172944) | Gap confirmed: `main` still omits `developer` item in `initial_items` | Yes (PR #172944 confirmed `developer` item works) | Yes (assert `developer` item sent in `history`) | **Yes** (verify behavior against target Hermes version) |
| Slow tool call outlasting voice silence timeout on ChatGPT subscription | Floor/progress cadence verified in Desktop (`voice-live-floor.ts`) | **No** — ChatGPT subscription idle/connection lifetime is undocumented (#171290) | Yes (simulated slow tool + timer logic) | **Yes** (real slow harmless tool call >30-60 s on subscription) |
| Room resumption, expiry -> fresh thread + Hindsight recall | Session create/resume/detach & memory hooks verified in `gateway/session_controls.py` & `tui_gateway/session_lifecycle.py` | Yes (Hermes sessions) | Yes (mock session store + expiry rules) | **Yes** (real Hindsight recall across fresh thread) |
| Two-room isolation, natural-language handoff, background return, late-reply isolation | `llm.oneshot` & per-session routing verified in `gateway/session_llm_oneshot.py` | Bridge-owned logic (not in Hermes) | Yes (full two-room simulated harness) | Yes (end-to-end spoken acceptance test) |
| Policy / quota stability of `chatgpt.com/backend-api/codex/realtime/calls` | Open question in #171290 (`OpenAI-Alpha: quicksilver=v2`) | Works today in PR #169089/#172944 | No | Ongoing operational risk; mitigated by `VoiceEngine` seam |
