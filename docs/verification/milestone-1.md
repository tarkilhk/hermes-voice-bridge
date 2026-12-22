# Milestone 1 Verification Report & Live Operator Runbook

**Verification boundary (non-negotiable):**

- **Offline-simulated verification (COMPLETE):** Verified on 2026-12-22 against local protocol-seam harnesses (`FakeHermesServer`, real `aiortc` `LoopbackGptLivePeer` speaking `frameless_bidi`, and real WebSocket `SimulatedRoomClient`) plus the built headless `hermes-voice-bridge:dev` Docker container. **116 / 116** pytest checks (`uv run pytest -W error`, including 10 independent audit hardening regressions) and **5 / 5** Docker container E2E smoke checks (`uv run python scripts/docker_smoke_test.py`) passed.
- **Live ChatGPT subscription verification (PENDING OPERATOR RUN):** **No live credentials were accessed, `~/.hermes` was never read, and no live provider or Hermes Gateway calls were initiated.** A simulated peer cannot prove ChatGPT subscription compatibility, `gpt-live-1.1-codex` persona handling, or subscription connection survival during slow tool calls. Hardware purchase remains gated on the operator completing the live runbook below.

See [GLOSSARY.md](../../GLOSSARY.md) for terminology (**Voice**, **Agent**, **Delegation**, **Approval**, **Live voice connection**, **Room conversation**, **Handoff**, **Background conversation**, **Long-term memory**) and [upstream-verification.md](../research/upstream-verification.md) for the upstream source audit.

---

## 1. Milestone 1 Acceptance Matrix

| # | Design Requirement ([docs/design.md](../design.md)) | Offline Automated Verification (Simulated) | Live ChatGPT Subscription Verification |
|---|---|---|---|
| 1 | **Headless Docker container without Hermes Desktop; two-room browser simulator (`kitchen` / `office`) connects only to the bridge, never directly to GPT-Live** | **PASS (offline)** — `tests/test_room_transport_e2e.py::test_healthz_and_static_simulator_assets_no_direct_gpt_live`, `tests/test_two_room_handoff_e2e.py::test_two_room_browser_simulator_serves_kitchen_office_ui_cleanly`, `scripts/docker_smoke_test.py` (`healthz`, `browser_simulator_html`, `kitchen_full_voice_cycle`) | `PENDING OPERATOR RUN` (no live credentials accessed or provider calls initiated) |
| 2 | **ChatGPT subscription-only auth; no API key required; fail-closed with zero paid-API/Nous fallback and local alert on error** | **PASS (offline)** — `tests/test_gpt_live_engine.py::test_preflight_fails_closed_on_non_subscription_status`, `test_rejects_auth_fallback_before_set_remote_description`, `test_rejects_wrong_protocol_before_set_remote_description`, `tests/test_room_transport_e2e.py::test_subscription_error_fails_closed_emits_alert_and_discards_preconnect_audio`, `tests/test_probe_e2e.py::test_probe_cli_subprocess_success_and_fail_closed`, `scripts/docker_smoke_test.py` (`fail_closed_auth_auto`: `alert_code="subscription_unavailable"`, 0 SDP calls) | `PENDING OPERATOR RUN` (confirm live `voice.gpt_live.auth: subscription` never falls back) |
| 3 | **Unmodified Hermes gateway compatibility (`/api/audio/voice-live/*`, `/api/ws`) + headless `aiortc` WebRTC + `oai-events` `frameless_bidi` + PR #172944 persona mitigation** | **PASS (offline)** — `tests/test_frameless_bidi.py` (16 test cases: 500-byte UTF-8 chunking, speakable/commentary appends, decode), `tests/test_gpt_live_engine.py::test_real_aiortc_loopback_sdp_datachannel_and_audio_roundtrip`, `test_developer_persona_injection_enabled_and_disabled`, `tests/test_hermes_client.py` (4 tests), `tests/test_probe_e2e.py::test_run_probe_end_to_end_cycle`, `scripts/docker_smoke_test.py` (`kitchen_full_voice_cycle`) | `PENDING OPERATOR RUN` (**highest-risk check** — run `hermes-voice-probe` first) |
| 4 | **One-breath wake & pre-connect audio buffering (FIFO order, zero loss/duplication, no ambient audio before wake, zero audio files persisted)** | **PASS (offline)** — `tests/test_utterance.py::test_preconnect_audio_buffer_fifo_bounded_and_cleared_on_drain_and_clear`, `test_preconnect_audio_buffer_default_10s_capacity`, `tests/test_room_transport_e2e.py::test_preconnect_pcm16_fifo_order_zero_loss_zero_duplication`, `test_hangup_while_connecting_cancels_cleanly_and_clears_buffer`, `test_zero_audio_files_written_to_disk_during_full_lifecycle`, `tests/test_audio.py::test_queued_pcm_track_bounded_ring_and_discard_on_stop`, `scripts/docker_smoke_test.py` (`kitchen_full_voice_cycle`, `zero_audio_files_in_container`: 0 `/tmp` files, 0 audio files) | `PENDING OPERATOR RUN` (note: physical wake-word detection and room acoustics remain separate device tests) |
| 5 | **Speak request, Delegate to the Agent (factual Q&A and harmless tool call on `surface="voice-live"`), hear spoken reply, and interrupt (barge-in)** | **PASS (offline)** — `tests/test_room_transport_e2e.py::test_e2e_spoken_request_delegation_and_streamed_pcm16_reply`, `test_barge_in_flushes_playback_drops_late_deltas_and_interrupts_hermes`, `test_mid_sentence_pause_hold_and_mid_turn_aside_correction_e2e`, `tests/test_utterance.py` (7 tests), `tests/test_resilience_e2e.py::test_silence_timer_cancelled_by_user_speech_and_barge_in`, `scripts/docker_smoke_test.py` (`kitchen_full_voice_cycle`: 21 non-silent inbound frames, 81,568 returned PCM16 bytes, peak 9,175) | `PENDING OPERATOR RUN` (factual Q&A, harmless tool call, and barge-in via browser simulator) |
| 6 | **Slow tool call outlasts silence timeout without hangup; user can keep talking, hear progress updates, and receive the result** | **PASS (offline)** — `tests/test_floor.py` (6 tests: `ProgressCadence` 12 s -> 52 s -> 132 s -> 212 s -> 292 s, backoff reset, quiet windows, held tool note never delivered while idle), `tests/test_resilience_e2e.py::test_slow_delegation_outlasts_silence_timeout_emits_progress_and_hangs_up_after_playback`, `test_held_tool_note_not_sent_while_idle_delivered_when_user_speaks` | `PENDING OPERATOR RUN` (**critical:** ChatGPT subscription connection survival during slow/quiet Delegation is undocumented upstream) |
| 7 | **Silence timer starts after playback finishes (default 15 s, configurable); natural-language hangup without command keywords; hangup never cancels active Delegation** | **PASS (offline)** — `tests/test_config.py` (10 tests), `tests/test_resilience_e2e.py::test_natural_language_farewell_hangs_up_after_goodbye_playback_without_keywords`, `test_natural_language_farewell_silent_goodbye_uses_fallback_timer`, `test_farewell_cancelled_if_user_continues_speaking`, `test_hangup_during_active_delegation_never_interrupts_hermes` | `PENDING OPERATOR RUN` |
| 8 | **Agent-owned Approval and Clarify flows (no added or auto-granted Approvals; silence or ambiguity never approves)** | **PASS (offline)** — `tests/test_resilience_e2e.py::test_spoken_approval_approve_and_deny_via_oneshot`, `test_approval_ambiguous_reply_and_silence_timeout_never_approve`, `test_approval_answered_mid_speech_and_llm_error_never_approves`, `test_spoken_clarify_answered_naturally_via_oneshot` | `PENDING OPERATOR RUN` |
| 9 | **Room conversation resumption within inactivity window (30 min default), expiry -> fresh thread + Long-term memory recall via Hermes Hindsight without inheriting old transcript (no direct Hindsight store in bridge)** | **PASS (offline)** — `tests/test_room_continuity_e2e.py` (15 tests including `test_e2e_reconnect_within_inactivity_window_resumes_same_session_and_seeds_gpt_live_history`, `test_e2e_inactivity_expiry_detaches_starts_fresh_thread_and_preserves_hindsight_long_term_memory`, `test_e2e_room_and_device_identity_delivered_to_both_gpt_live_and_hermes_every_turn`, `test_e2e_independent_room_inactivity_windows_across_two_rooms`, `test_no_hindsight_imports_or_separate_memory_store_in_bridge_code`, `test_json_state_persistence_roundtrip_and_no_transcript_or_audio_leakage`) | `PENDING OPERATOR RUN` (real Hindsight recall across fresh thread after inactivity expiry) |
| 10 | **Two rooms keep independent Room conversations; distinct wake switches active audio device without transferring thread; explicit natural-language Handoff moves thread, updates room/device context, parks displaced Background conversation with independent timer, supports return before expiry, and isolates late replies/Approvals** | **PASS (offline)** — `tests/test_two_room_handoff_e2e.py` (11 tests including `test_room_coordinator_handoff_moves_not_copies_and_parks_dest_background`, `test_room_coordinator_return_to_background_swaps_and_enforces_independent_timer`, `test_e2e_two_rooms_independent_sessions_and_wake_switches_device_without_interrupt`, `test_e2e_natural_language_handoff_moves_thread_updates_context_and_kitchen_starts_fresh`, `test_e2e_handoff_confirm_and_return_to_background_before_and_after_expiry`, `test_e2e_late_reply_and_late_approval_strictly_isolated_across_room_switch_and_handoff`, `test_e2e_return_to_background_with_followup_prompt_and_pending_approval_precedence`), `tests/test_room_transport_e2e.py::test_second_room_wake_switches_active_device_cleanly` | `PENDING OPERATOR RUN` (live two-room `kitchen` <-> `office` Handoff, Background conversation return, and late-reply isolation) |
| 11 | **Voice engine modularity seam (room coordination and device audio decoupled from `GptLiveEngine`)** | **PASS (offline)** — `VoiceEngine` / `VoiceConnection` protocols in `src/hermes_voice_bridge/voice/engine.py`, `tests/test_room_transport_e2e.py::test_collaborator_hooks_for_tickets_3_and_4`, `tests/test_room_continuity_e2e.py::test_room_coordinator_protocol_conformance_and_config_factory` | `N/A` (architectural seam verified offline) |
| 12 | **Security & reliability hardening (independent code/spec audit)** | **PASS (offline)** — `tests/test_review_regressions.py` (10 tests: `HERMES_SESSION_TOKEN` redacted from WS errors/logs/alerts/`repr`, call-keyed resilience state across concurrent hangup+wake, non-delegated utterance buffer cleanup, unexpected DataChannel & Hermes WS disconnect unblocking, explicit Approval choice allow-list, progress-update barge-in preserving slow Delegation, browser `playback_done` debounce & worklet load guard) | `N/A` (verified offline) |

### Offline Automated Run Summary (2026-12-22)

- **Unit & protocol-seam E2E suite:** `uv run pytest -W error` -> **116 passed, 0 warnings** (`15.27 s`).
- **Docker container E2E smoke test:**
  - Image build: `docker build -t hermes-voice-bridge:dev .` -> succeeded cleanly.
  - Smoke run: `uv run python scripts/docker_smoke_test.py` -> **5 / 5 checks passed** in `3.71 s` against the built container running with `--network=host --read-only --tmpfs /tmp`:
    1. `healthz`: HTTP 200 OK JSON (`ok: true`, `state: "idle"`).
    2. `browser_simulator_html`: HTTP 200 OK serving two-room (`kitchen` / `office`) HTML simulator (`5,959` bytes).
    3. `kitchen_full_voice_cycle`: WebSocket PCM16 `kitchen` wake -> pre-connect audio (`21` non-silent frames received by `LoopbackGptLivePeer`) -> Delegation to `FakeHermesServer` (`surface: "voice-live"`) -> spoken PCM16 audio returned to room client (`80,608` bytes, peak `9,175`) -> clean `client_hangup` + `session.close`.
    4. `fail_closed_auth_auto`: switching status to `auth="auto"` caused `office` wake to emit sanitized `alert` (`subscription_unavailable`) with **0** SDP session calls.
    5. `zero_audio_files_in_container`: `0` files in `/tmp`, `0` audio files in `/app`, `0` audio files in `docker diff`, and `0` leftover containers after exit.

---

## 2. Operator Live Verification Runbook

Run this procedure only when ready to test against your real, unmodified `hermes gateway` and existing ChatGPT subscription. Keep **Hermes Desktop closed** throughout to prove headless operation.

### Prerequisites on Unmodified `hermes gateway`

1. **Force ChatGPT subscription-only Voice auth (never `auto`):**
   In your Hermes profile config, ensure:
   ```yaml
   voice:
     gpt_live:
       auth: subscription
   webapp:
     enabled: true
     # Option A (recommended on single host): bind loopback and run Docker with --network=host
     host: 127.0.0.1
     port: 8080
     # Option B (Docker bridge network / host.docker.internal): bind non-loopback or Docker bridge IP
     # behind HERMES_DASHBOARD_SESSION_TOKEN (loopback rejects non-loopback Host headers).
   ```
2. **Confirm ChatGPT (`openai-codex`) OAuth sign-in is active** in Hermes and that no separate `OPENAI_API_KEY` fallback is needed (the bridge also fails closed if `/api/audio/voice-live/status` reports anything other than `auth == "subscription"` and `source == "ChatGPT subscription"`).
3. **Provision `HERMES_DASHBOARD_SESSION_TOKEN`** in the environment of `hermes gateway` (literal secret or `file:<path>`).
   - **Security note:** Because upstream `api_server` does not yet expose GPT-Live signalling ([NousResearch/hermes-agent#148597](https://github.com/NousResearch/hermes-agent/issues/148597)), `HERMES_DASHBOARD_SESSION_TOKEN` is operator-scoped. For tighter isolation in production, place a reverse proxy in front of `hermes gateway` allowing only `/api/audio/voice-live/*` and `/api/ws`, or keep the gateway on `127.0.0.1` with `--network=host`.
4. **Start `hermes gateway` headlessly** (no Hermes Desktop running) and verify your local preflight:
   ```bash
   export HERMES_SESSION_TOKEN="<your-HERMES_DASHBOARD_SESSION_TOKEN>"
   export HERMES_BASE_URL="http://127.0.0.1:8080"

   curl -fsS -H "Authorization: Bearer ${HERMES_SESSION_TOKEN}" \
     "${HERMES_BASE_URL}/api/audio/voice-live/status" | jq '.engines["gpt-live"]'
   ```
   Confirm `"available": true`, `"auth": "subscription"`, and `"source": "ChatGPT subscription"` before proceeding.

### Build the Docker Image

```bash
docker build -t hermes-voice-bridge:dev .
```

### Step 1: Run `hermes-voice-probe` in Docker (Highest-Risk Proof First)

Run the standalone headless probe before opening the browser to verify WebRTC negotiation, `oai-events` `frameless_bidi`, ChatGPT subscription auth, `surface="voice-live"` Delegation, and PR #172944 `developer` persona injection.

```bash
docker run --rm --network=host \
  -e HERMES_BASE_URL="${HERMES_BASE_URL}" \
  -e HERMES_SESSION_TOKEN="${HERMES_SESSION_TOKEN}" \
  hermes-voice-bridge:dev \
  hermes-voice-probe --room probe-room --device headless-probe --timeout 20
```

- **What to check in the JSON output:**
  - `preflight.auth == "subscription"`, `preflight.source == "ChatGPT subscription"`, `preflight.model == "gpt-live-1.1-codex"`.
  - `webrtc_connect` succeeds and `voice_session_id` is populated.
  - Note: the probe injects a synthetic 400 ms 440 Hz tone. On a real GPT-Live endpoint, a pure tone may not trigger `delegation.created` (expected if the **Voice** waits for human speech); confirming clean `preflight`, `hermes_session_create`, `webrtc_connect`, and zero wire errors already validates SDP/ICE/DataChannel compatibility before moving to Step 2.
  - To test whether your target Hermes build already includes PR #172944, also compare live spoken identity with `INJECT_DEVELOPER_PERSONA=true` (default) vs `INJECT_DEVELOPER_PERSONA=false`.

### Step 2: Run the Headless Bridge Container and Two-Room Browser Simulator

**Option A — Loopback `hermes gateway` (`127.0.0.1:8080`, recommended single-host test):**

```bash
docker run --rm --name hermes-voice-bridge-live \
  --network=host \
  --read-only --tmpfs /tmp \
  -e HERMES_BASE_URL="http://127.0.0.1:8080" \
  -e HERMES_SESSION_TOKEN="${HERMES_SESSION_TOKEN}" \
  -e BRIDGE_HOST="127.0.0.1" \
  -e BRIDGE_PORT="8765" \
  -e SILENCE_TIMEOUT_S="15" \
  -e ROOM_INACTIVITY_TIMEOUT_S="1800" \
  -e INJECT_DEVELOPER_PERSONA="true" \
  hermes-voice-bridge:dev
```

**Option B — `docker compose up` (when `hermes gateway` listens on a non-loopback/Docker-reachable address):**

```bash
export HERMES_BASE_URL="http://host.docker.internal:8080"
export HERMES_SESSION_TOKEN="<your-HERMES_DASHBOARD_SESSION_TOKEN>"
# For fast Room conversation expiry testing, temporarily set ROOM_INACTIVITY_TIMEOUT_S=90
docker compose up --build
```

Open `http://127.0.0.1:8765` in a browser with microphone permission enabled and confirm `GET /healthz` returns `{"ok": true, ...}`.

### Step 3: Live Acceptance Test Script (Browser Simulator)

Execute these checks in order and record every outcome in Section 3:

1. **Persona, one-breath wake, and factual Q&A (`kitchen`):**
   - Click **Wake Kitchen** and immediately speak in one breath: *"Who are you, and what is the capital of Portugal?"*
   - Verify the **Voice** identifies as Hermes (not ChatGPT), first words are neither dropped nor repeated, the **Agent** answers, and spoken audio plays cleanly.
2. **Harmless tool call & barge-in (`kitchen`):**
   - Ask for a harmless read-only tool call (e.g., current local time, a read-only file/note lookup, or weather tool).
   - While the **Voice** is speaking the answer, speak over it (or click **Barge In**). Verify playback flushes immediately, the **Voice** listens to your interruption, and no stale reply fragments continue playing.
3. **Slow tool call exceeding silence timeout (`kitchen` — CRITICAL subscription survival check):**
   - With `SILENCE_TIMEOUT_S=15`, trigger a harmless slow tool call or multi-step **Delegation** taking `> 30–60 s`.
   - Stay silent past `15 s`: verify the **Live voice connection** stays open (no premature hangup), progress updates arrive on quiet cadence (starting around `12 s`), you can still speak mid-work, and the final result is spoken aloud when the **Agent** finishes.
   - Wait `> 15 s` of silence **after** playback finishes: verify the silence timer closes the **Live voice connection** cleanly and returns to `idle`.
   - Record the exact elapsed duration and whether ChatGPT's subscription WebRTC endpoint dropped or stayed alive.
4. **Natural-language hangup & active Delegation survival (`kitchen`):**
   - Start a request and say a natural farewell (e.g., *"That's all for now, thanks"*) without using any command keyword. Verify clean hangup after goodbye playback.
   - Optionally trigger a slow request and click **Hang Up** before completion; verify the **Agent** keeps the completed result in the originating thread without speaking it into another room.
5. **Room conversation resumption, expiry, and Hindsight Long-term memory (`kitchen`):**
   - Ask Hermes to remember a distinctive preference or fact (e.g., *"Remember that my favourite tea for this test is jasmine oolong"*).
   - Hang up, wake **Kitchen** again within `ROOM_INACTIVITY_TIMEOUT_S`, and ask a follow-up referring to the prior turn; verify the same **Room conversation** resumes.
   - Restart the bridge with a short window (e.g., `ROOM_INACTIVITY_TIMEOUT_S=60`), wait past expiry, wake **Kitchen**, and ask *"What tea did I tell you I like?"*
   - Verify a **fresh** Hermes thread starts (does not inherit the old transcript) while still recalling the retained fact through Hermes's Hindsight **Long-term memory**.
6. **Two-room isolation, explicit Handoff, Background conversation return, and late-reply isolation (`kitchen` <-> `office`):**
   - Start a distinct topic in **Kitchen** (e.g., *"Let's plan a pasta dinner"*), then click **Wake Office** and start an unrelated topic (e.g., *"Let's draft a short reminder about printer paper"*). Verify independent **Room conversations** and clean active-device switching.
   - In **Office**, say naturally: *"Continue the kitchen conversation."* Confirm if prompted; verify the kitchen thread moves to **Office** (with `office` room/device context on subsequent turns), **Kitchen** starts a fresh thread on its next normal wake, and the previous office thread becomes a **Background conversation**.
   - In **Office**, before `ROOM_INACTIVITY_TIMEOUT_S` expires, say: *"Go back to our previous conversation."* Verify the displaced office thread returns.
   - Trigger a slow reply in **Kitchen**, switch to **Office** (or perform a **Handoff**) before the reply completes, and verify the late reply (or late **Approval** prompt) never leaks into the wrong room's audio or thread.
7. **Fail-closed check (live guard):**
   - Temporarily confirm zero audio files exist in the running container (`docker exec hermes-voice-bridge-live find /tmp -type f` returns empty).
   - Optionally test with a non-subscription profile (`voice.gpt_live.auth: auto`) and confirm the browser receives a local `subscription_unavailable` alert with zero SDP calls.

---

## 3. Live Verification Results Log (Complete Before Hardware Purchase)

Fill in this table during the operator live run before committing to room speaker hardware:

| Field | Recorded Value |
|---|---|
| Run date / operator | _pending_ |
| Target `hermes-agent` commit / version | _pending_ |
| Target Hermes has PR #172944 merged? (`yes` / `no`) | _pending_ |
| `INJECT_DEVELOPER_PERSONA` setting used (`true` / `false`) | _pending_ |
| `hermes-voice-probe` preflight (`auth`, `source`, `model`) | _pending_ |
| `hermes-voice-probe` WebRTC + DataChannel connect time (ms) | _pending_ |
| Voice identified as Hermes (not ChatGPT)? (`pass` / `fail`) | _pending_ |
| One-breath wake / pre-connect first-word integrity (`pass` / `fail`) | _pending_ |
| Factual Q&A + harmless tool call (`pass` / `fail`, latency notes) | _pending_ |
| Barge-in playback flush + Agent interrupt (`pass` / `fail`) | _pending_ |
| Slow tool call duration tested (s) vs `SILENCE_TIMEOUT_S` (s) | _pending_ |
| ChatGPT subscription connection survived slow tool call? (`pass` / `fail`, disconnect time if any) | _pending_ |
| Progress updates heard during quiet slow tool wait? (`pass` / `fail`) | _pending_ |
| Post-playback silence timer hangup (`pass` / `fail`) | _pending_ |
| Room resumption within inactivity window (`pass` / `fail`) | _pending_ |
| Post-expiry fresh thread + Hindsight Long-term memory recall (`pass` / `fail`) | _pending_ |
| Two-room isolation + `kitchen` -> `office` Handoff (`pass` / `fail`) | _pending_ |
| Office Background conversation return before/after expiry (`pass` / `fail`) | _pending_ |
| Late reply / Approval isolation across room switch (`pass` / `fail`) | _pending_ |
| Container `/tmp` audio files after session (`0` expected) | _pending_ |
| Subscription rate-limit / quota / policy issues observed | _pending_ |
| **Go / No-Go decision for room hardware purchase** | _pending_ |
