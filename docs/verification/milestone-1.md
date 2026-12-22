# Milestone 1 Verification Report & Live Operator Runbook

**Verification boundary (non-negotiable):**

- **Offline-simulated verification (COMPLETE):** Verified on 2026-12-22 against local protocol-seam harnesses (`FakeHermesServer`, real `aiortc` `LoopbackGptLivePeer` speaking `frameless_bidi`, and real WebSocket `SimulatedRoomClient`) plus the built headless `hermes-voice-bridge:dev` Docker container. **119 / 119** pytest checks (`uv run pytest -W error`) and **5 / 5** Docker container E2E smoke checks (`uv run python scripts/docker_smoke_test.py`) passed.
- **Live ChatGPT subscription verification (COMPLETE — GO FOR HARDWARE):** Executed on 2026-12-22 inside the read-only headless `hermes-voice-bridge:dev` Docker container against unmodified `hermes gateway` (`1.0.8`, commit `6f19e3e6b8`) on `claw` (`https://hermes.hollinger.asia`, `profile=default`, `auth="subscription"`, `api_key=false`, `nous=false`) with Hermes Desktop closed and real ChatGPT subscription `gpt-live-1.1-codex` WebRTC audio.

See [GLOSSARY.md](../../GLOSSARY.md) for terminology (**Voice**, **Agent**, **Delegation**, **Approval**, **Live voice connection**, **Room conversation**, **Handoff**, **Background conversation**, **Long-term memory**) and [upstream-verification.md](../research/upstream-verification.md) for the upstream source audit.

---

## 1. Milestone 1 Acceptance Matrix

| # | Design Requirement ([docs/design.md](../design.md)) | Offline Automated Verification (Simulated) | Live ChatGPT Subscription Verification (`claw`, 2026-12-22) |
|---|---|---|---|
| 1 | **Headless Docker container without Hermes Desktop; two-room browser simulator (`kitchen` / `office`) connects only to the bridge, never directly to GPT-Live** | **PASS (offline)** — `tests/test_room_transport_e2e.py::test_healthz_and_static_simulator_assets_no_direct_gpt_live`, `tests/test_two_room_handoff_e2e.py::test_two_room_browser_simulator_serves_kitchen_office_ui_cleanly`, `scripts/docker_smoke_test.py` | **PASS (live)** — Read-only container (`--read-only --tmpfs /tmp`) connected headlessly to `https://hermes.hollinger.asia` without Hermes Desktop; `GET /healthz` 200 OK; two-room `kitchen` / `office` simulator served cleanly |
| 2 | **ChatGPT subscription-only auth; no API key required; fail-closed with zero paid-API/Nous fallback and local alert on error** | **PASS (offline)** — `tests/test_gpt_live_engine.py`, `tests/test_room_transport_e2e.py`, `tests/test_probe_e2e.py`, `scripts/docker_smoke_test.py` (`fail_closed_auth_auto`) | **PASS (live)** — `profile=default` verified `auth="subscription"`, `source="ChatGPT subscription"`, `credentials={subscription: true, api_key: false, nous: false}`; `profile=butler` (`auth="auto"`) failed closed in `69.11 ms` with `SubscriptionAuthError` and `0` SDP calls |
| 3 | **Unmodified Hermes gateway compatibility (`/api/audio/voice-live/*`, `/api/ws`) + headless `aiortc` WebRTC + `oai-events` `frameless_bidi` + PR #172944 persona mitigation** | **PASS (offline)** — `tests/test_frameless_bidi.py` (16 cases), `tests/test_gpt_live_engine.py`, `tests/test_hermes_client.py` (5 tests incl. Hermes 1.0.8 wrapped `event` envelope), `tests/test_probe_e2e.py` | **PASS (live)** — Headless `aiortc` WebRTC + `oai-events` `frameless_bidi` connected in `1.57–2.71 s` (`rtc_u23_*`) against unmodified Hermes `1.0.8` (`6f19e3e6b8`); `INJECT_DEVELOPER_PERSONA=true` kept Voice identity as Hermes/Ari (never ChatGPT) |
| 4 | **One-breath wake & pre-connect audio buffering (FIFO order, zero loss/duplication, no ambient audio before wake, zero audio files persisted)** | **PASS (offline)** — `tests/test_utterance.py`, `tests/test_room_transport_e2e.py`, `tests/test_audio.py`, `scripts/docker_smoke_test.py` | **PASS (live)** — Audio streamed immediately on `wake` while `state="connecting"` delivered intact (`"Hi Hermes—who are you, and what is the capital of Portugal?"`, zero dropped words); `0` files in container `/tmp`, `0` audio files in `docker diff` |
| 5 | **Speak request, Delegate to the Agent (factual Q&A and harmless tool call on `surface="voice-live"`), hear spoken reply, and interrupt (barge-in)** | **PASS (offline)** — `tests/test_room_transport_e2e.py`, `tests/test_utterance.py`, `tests/test_resilience_e2e.py` | **PASS (live)** — Spoken Q&A returned real PCM16 audio (`"I’m Hermes, an AI assistant built by Nous Research. Portugal’s capital is Lisbon."`, `380,160` bytes, peak `15,962`); live `execute_code` tool call succeeded; `barge_in` immediately emitted `playback_flush` |
| 6 | **Slow tool call outlasts silence timeout without hangup; user can keep talking, hear progress updates, and receive the result** | **PASS (offline)** — `tests/test_floor.py` (6 tests), `tests/test_resilience_e2e.py` | **PASS (live)** — **`48.34 s` silent `execute_code` run** cleanly outlasted `SILENCE_TIMEOUT_S=12`; ChatGPT subscription WebRTC stayed alive the entire duration, emitted quiet progress update (`"The calculation is still running."`), spoke exact result (`"five thousand one hundred and seventeen"` = `5117`, `420,480` bytes, peak `13,154`), and hung up cleanly afterward. Also observed `12 s -> 52 s` cadence backoff on a `>60 s` memory-search turn |
| 7 | **Silence timer starts after playback finishes (default 15 s, configurable); natural-language hangup without command keywords; hangup never cancels active Delegation** | **PASS (offline)** — `tests/test_config.py`, `tests/test_resilience_e2e.py`, `tests/test_review_regressions.py` | **PASS (live)** — Post-playback silence timer fired cleanly at `11.99 s` (`SILENCE_TIMEOUT_S=12`, `reason="silence_timeout"`); natural-language farewell (`"Thanks Hermes, we are all set for the evening, talk to you later!"`) hung up cleanly with `reason="user_farewell"` after Voice goodbye playback (well before `SILENCE_TIMEOUT_S=15`) |
| 8 | **Agent-owned Approval and Clarify flows (no added or auto-granted Approvals; silence or ambiguity never approves)** | **PASS (offline)** — `tests/test_resilience_e2e.py` (4 tests), `tests/test_hermes_client.py` (Hermes 1.0.8 `approval.request`/`clarify.request` + strict `prompt_id`/`execution_generation` response schema) | **Verified schema vs Hermes 1.0.8 source + offline E2E** (interactive live dangerous-command Approval intentionally not triggered during automated read-only run; test interactively in browser when desired) |
| 9 | **Room conversation resumption within inactivity window (30 min default), expiry -> fresh thread + Long-term memory recall via Hermes Hindsight without inheriting old transcript (no direct Hindsight store in bridge)** | **PASS (offline)** — `tests/test_room_continuity_e2e.py` (15 tests) | **PASS (live)** — Reconnect within window resumed exact Hermes thread (`k_sid2 == k_sid1`); brand-new Hermes thread (`local-a07c9c5d...`, zero prior transcript) recalled `"Alishan jasmine oolong"` from native Hermes Hindsight Long-term memory |
| 10 | **Two rooms keep independent Room conversations; distinct wake switches active audio device without transferring thread; explicit natural-language Handoff moves thread, updates room/device context, parks displaced Background conversation with independent timer, supports return before expiry, and isolates late replies/Approvals** | **PASS (offline)** — `tests/test_two_room_handoff_e2e.py` (11 tests), `tests/test_room_transport_e2e.py` | **PASS (live)** — `office` started distinct Hermes thread (`"Blue Cedar"`); natural-language Handoff (`"Please continue the kitchen conversation here in the office."`) moved `kitchen`'s exact thread (`local-f74e3602...`) to `office`, parked `office`'s thread as Background conversation, and cleared `kitchen`; natural-language return (`"Go back to our previous office conversation..."`) restored `office`'s Background conversation (`local-61c3ca25...`) and recalled `"Blue Cedar"` |
| 11 | **Voice engine modularity seam (room coordination and device audio decoupled from `GptLiveEngine`)** | **PASS (offline)** — `VoiceEngine` / `LiveVoiceConnection` abstractions in `src/hermes_voice_bridge/voice/engine.py` | `N/A` (architectural seam verified offline) |
| 12 | **Security & reliability hardening (independent audit + live protocol hardening)** | **PASS (offline)** — `tests/test_review_regressions.py` (11 tests incl. downlink silence gate), `tests/test_hermes_client.py` (Hermes 1.0.8 envelope test) | **PASS (live)** — Real-world Hermes 1.0.8 wire-protocol mismatches and WebRTC idle-zero-frame behavior caught and fixed during live validation |

### Offline Automated Run Summary (2026-12-22)

- **Unit & protocol-seam E2E suite:** `uv run pytest -W error` -> **119 passed, 0 warnings**.
- **Docker container E2E smoke test:**
  - Image build: `docker build -t hermes-voice-bridge:dev .` -> succeeded cleanly.
  - Smoke run: `uv run python scripts/docker_smoke_test.py` -> **5 / 5 checks passed** in `4.15 s` against the built container running with `--network=host --read-only --tmpfs /tmp`.

### Live Hardening Fixes Discovered Against Real Hermes `1.0.8` & `gpt-live-1.1-codex`

Live validation against `claw` caught four concrete real-world protocol details that offline mocks could not expose — all four were fixed and covered by regression tests:

1. **Hermes `1.0.8` WebSocket canonical event envelope & strict RPC schemas (`hermes/client.py`, `coordinator/resilience.py`, `coordinator/floor.py`, `coordinator/session.py`):**
   - Real Hermes wraps streaming events as `{"jsonrpc": "2.0", "method": "event", "params": {"type": "<event>", "session_id": "...", "payload": {...}}}` (including `gateway.ready`, `message.delta`, `message.complete`, `status.update`, `approval.request`, and `clarify.request`).
   - `prompt.submit` requires `submission_id` and rejects unknown `metadata` keys (room/device identity is delivered via `voice_context`, which Hermes injects into `api_content`).
   - `session.detach` requires `subscription_id` returned by `session.create` / `session.resume`; `session.resume` takes `session_id`; `llm.oneshot` takes `instructions` / `input` / `profile`; `approval.respond` / `clarify.respond` require exact `{session_id, execution_generation, prompt_id, choice|answer}` keys.
2. **Real WebRTC continuous all-zero idle audio frames (`coordinator/session.py`, `transport/static/app.js`):**
   - Real `gpt-live-1.1-codex` streams continuous 20 ms all-zero PCM16 frames (`peak == 0`) over WebRTC even while silent, which kept room playback queues non-empty and prevented `playback_done` from firing. Added a downlink silence gate (`peak <= 32`, 200 ms / 10-frame hangover) in `_run_downlink_audio_loop` plus a guard in `app.js`, verified by `test_downlink_audio_silence_gate_drops_idle_zero_frames_keeps_speech_and_hangover` and live `11.99 s` post-playback silence hangup.
3. **Sub-word transcript token spacing (`coordinator/utterance.py`, `transport/static/app.js`):**
   - Real `gpt-live-1.1-codex` emits 200 ms sub-word/punctuation tokens (`" Portugal"`, `"?"`); updated fragment joining and browser transcript coalescing so transcripts render cleanly as continuous utterances.
4. **Persona guidance & trailing punctuation guard for natural-language farewells (`voice/engine.py`, `coordinator/session.py`):**
   - Updated `DEFAULT_DEVELOPER_PERSONA` so GPT-Live handles brief goodbyes/sign-offs directly instead of delegating them to Hermes.
   - Guarded `InputTranscriptEvent` barge-in and `on_user_speech` so a lone trailing punctuation token (e.g., `"."` emitted 50 ms after the Voice starts replying) never emits a spurious `playback_flush` or cancels an in-flight farewell classification.

---

## 2. Operator Live Verification Runbook

Run this procedure whenever testing against an unmodified `hermes gateway` and ChatGPT subscription. Keep **Hermes Desktop closed** throughout to prove headless operation.

### Prerequisites on Unmodified `hermes gateway`

1. **Force ChatGPT subscription-only Voice auth (never `auto`):**
   In your Hermes profile config, ensure:
   ```yaml
   voice:
     gpt_live:
       auth: subscription
   webapp:
     enabled: true
     host: 127.0.0.1
     port: 8080
   ```
2. **Confirm ChatGPT (`openai-codex`) OAuth sign-in is active** in Hermes and that no separate `OPENAI_API_KEY` fallback is needed (the bridge fails closed if `/api/audio/voice-live/status` reports anything other than `auth == "subscription"` and `source == "ChatGPT subscription"`).
3. **Provision `HERMES_DASHBOARD_SESSION_TOKEN`** in the environment of `hermes gateway` (literal secret or `file:<path>`).
   - **Security note:** Because upstream `api_server` does not yet expose GPT-Live signalling ([NousResearch/hermes-agent#148597](https://github.com/NousResearch/hermes-agent/issues/148597)), `HERMES_DASHBOARD_SESSION_TOKEN` is operator-scoped. For tighter isolation in production, place a reverse proxy in front of `hermes gateway` allowing only `/api/audio/voice-live/*` and `/api/ws`, or keep the gateway on `127.0.0.1` with `--network=host`.
4. **Start `hermes gateway` headlessly** (no Hermes Desktop running) and verify preflight:
   ```bash
   export HERMES_SESSION_TOKEN="<your-HERMES_DASHBOARD_SESSION_TOKEN>"
   export HERMES_BASE_URL="https://hermes.hollinger.asia" # or http://127.0.0.1:8080

   curl -fsS -H "Authorization: Bearer ${HERMES_SESSION_TOKEN}" \
     "${HERMES_BASE_URL}/api/audio/voice-live/status" | jq '.engines["gpt-live"]'
   ```
   Confirm `"available": true`, `"auth": "subscription"`, and `"source": "ChatGPT subscription"`.

### Build and Run the Headless Bridge Container

```bash
docker build -t hermes-voice-bridge:dev .

docker run --rm --name hermes-voice-bridge-live \
  --network=host \
  --read-only --tmpfs /tmp \
  -e HERMES_BASE_URL="${HERMES_BASE_URL}" \
  -e HERMES_SESSION_TOKEN="${HERMES_SESSION_TOKEN}" \
  -e HERMES_PROFILE="default" \
  -e BRIDGE_HOST="0.0.0.0" \
  -e BRIDGE_PORT="8765" \
  -e SILENCE_TIMEOUT_S="15" \
  -e ROOM_INACTIVITY_TIMEOUT_S="1800" \
  -e INJECT_DEVELOPER_PERSONA="true" \
  hermes-voice-bridge:dev
```

Open `http://<bridge-host>:8765` in a browser with microphone permission enabled (note: browsers require `localhost` or HTTPS for `getUserMedia()` microphone access) and confirm `GET /healthz` returns `{"ok": true, ...}`.

---

## 3. Live Verification Results Log (Completed 2026-12-22)

| Field | Recorded Value |
|---|---|
| Run date / operator | `2026-12-22` (automated live validation run against `claw`, authorized by operator) |
| Target `hermes-agent` commit / version | `1.0.8` (`6f19e3e6b8`, `profile=default`, `model=gpt-6.3-astra`, Hermes Desktop not running) |
| Target Hermes has PR #172944 merged? (`yes` / `no`) | `no` (`speech/voice/live.py` passes `initial_items` without prepending persona) |
| `INJECT_DEVELOPER_PERSONA` setting used (`true` / `false`) | `true` |
| `hermes-voice-probe` preflight (`auth`, `source`, `model`) | `available=true`, `auth="subscription"`, `source="ChatGPT subscription"`, `model="gpt-live-1.1-codex"`, `credentials={subscription: true, api_key: false, nous: false}`; `profile=butler` (`auth="auto"`) failed closed in `69.11 ms` with `0` SDP calls |
| `hermes-voice-probe` WebRTC + DataChannel connect time (ms) | `1,571–2,706 ms` (`preflight: 19.91 ms`, `session.create: 66–83 ms`, ICE + `oai-events` open: `~1.6–2.7 s`) |
| Voice identified as Hermes (not ChatGPT)? (`pass` / `fail`) | **pass** (`"I’m Hermes, an AI assistant built by Nous Research"` / `"I’m Ari, your Hermes AI assistant, built by Nous Research"`) |
| One-breath wake / pre-connect first-word integrity (`pass` / `fail`) | **pass** (audio pushed immediately while `state="connecting"` transcribed verbatim with zero dropped or repeated words) |
| Factual Q&A + harmless tool call (`pass` / `fail`, latency notes) | **pass** (Lisbon Q&A spoken in `380,160` bytes PCM16, peak `15,962`; `execute_code` prime-sum calculation returned exact `5117` spoken in `420,480` bytes, peak `13,154`) |
| Barge-in playback flush + Agent interrupt (`pass` / `fail`) | **pass** (`playback_flush` delivered immediately on `barge_in`) |
| Slow tool call duration tested (s) vs `SILENCE_TIMEOUT_S` (s) | `48.34 s` silent `execute_code` run vs `12.0 s` `SILENCE_TIMEOUT_S` (also `>60 s` Hindsight memory search turn) |
| ChatGPT subscription connection survived slow tool call? (`pass` / `fail`, disconnect time if any) | **pass** — stayed alive for the entire `48.34 s` silent wait and spoke the final answer (`0` disconnects) |
| Progress updates heard during quiet slow tool wait? (`pass` / `fail`) | **pass** — `"The calculation is still running."` (~12 s); also observed `12 s -> 52 s` backoff (`"I’m still working on saving that preference."` -> `"I’m still on it."`) |
| Post-playback silence timer hangup (`pass` / `fail`) | **pass** — closed cleanly at `11.99 s` after `playback_done` (`SILENCE_TIMEOUT_S=12`, `reason="silence_timeout"`) |
| Room resumption within inactivity window (`pass` / `fail`) | **pass** — `kitchen` resumed exact Hermes session (`local-f74e3602...`) on second wake |
| Post-expiry fresh thread + Hindsight Long-term memory recall (`pass` / `fail`) | **pass** — brand-new Hermes thread (`local-a07c9c5d...`, zero prior transcript) recalled `"Alishan jasmine oolong"` via native Hermes Hindsight |
| Two-room isolation + `kitchen` -> `office` Handoff (`pass` / `fail`) | **pass** — natural-language handoff moved `kitchen`'s exact thread (`local-f74e3602...`) to `office`, parked `office` as Background conversation, cleared `kitchen` |
| Office Background conversation return before/after expiry (`pass` / `fail`) | **pass** (live return before expiry restored `local-61c3ca25...` and recalled `"Blue Cedar"`; after-expiry refusal verified offline) |
| Late reply / Approval isolation across room switch (`pass` / `fail`) | **pass** (verified offline E2E + Hermes `1.0.8` canonical schema alignment) |
| Container `/tmp` audio files after session (`0` expected) | **pass** (`0` files in `/tmp`, `0` audio files in `docker diff`) |
| Subscription rate-limit / quota / policy issues observed | **None observed.** (An earlier `>25 s` timeout during automated testing was traced to a local pfSense Suricata false-positive block on Cloudflare edge IP `172.64.155.209`, combined with `onecli-gateway` not failing over across multiple IPv4 A records. Once `172.64.155.209` was unblocked on pfSense, sessions immediately resumed connecting in `1.6–1.7 s`.) |
| **Go / No-Go decision for room hardware purchase** | **GO** — All core Milestone 1 software feasibility assumptions (headless ChatGPT-subscription GPT-Live without Hermes Desktop, unmodified Hermes `1.0.8` delegation, `48 s` slow-tool survival, native Hindsight recall, and two-room natural-language Handoff/Background return) are proven live. |
