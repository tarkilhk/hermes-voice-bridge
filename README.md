<a href="assets/icons/"><img align="right" src="assets/icons/icon.svg" width="96" height="96" alt="Hermes Voice Bridge icon set"></a>

# Hermes Voice Bridge

Talk to your existing Hermes agent through inexpensive, programmable speakers in different rooms. Each device listens locally for a wake word. Once activated, GPT-Live handles two-way speech and Hermes answers questions, uses tools and applies its usual approval policy. Home Assistant is optional.

**Status: Milestone 1 live-verified; Milestone 3 (Protected Local Admin UI) implemented and verified; Milestone 2 (Home Assistant Voice PE firmware & HAOS Add-on) built and ready for physical hardware bring-up.** The headless Docker bridge, two-room browser simulator (`/`), protected local admin console (`/admin`), Home Assistant Voice Preview Edition ESPHome overlay (`firmware/voice-pe/`), and multi-arch HAOS Add-on (`hermes_voice_bridge/`) pass automated offline and container E2E checks. Milestone 1 has also been live-verified against unmodified Hermes `1.0.8` and ChatGPT subscription `gpt-live-1.1-codex` — see [Milestone 1 verification report & live runbook](docs/verification/milestone-1.md).

## Quick start (offline tests and Docker)

```bash
# Run the full offline unit and protocol-seam E2E test suite
uv run pytest -W error

# Build the headless Docker image
docker build -t hermes-voice-bridge:dev .

# Run the offline Docker container E2E smoke test (uses local loopback fakes; no live credentials)
uv run python scripts/docker_smoke_test.py
```

To run the headless bridge against your own unmodified `hermes gateway` (`voice.gpt_live.auth: subscription`, `webapp.enabled: true`, `HERMES_DASHBOARD_SESSION_TOKEN` configured), follow the step-by-step [live operator runbook](docs/verification/milestone-1.md#2-operator-live-verification-runbook):

```bash
export HERMES_BASE_URL="http://host.docker.internal:8080"
export HERMES_SESSION_TOKEN="<your-HERMES_DASHBOARD_SESSION_TOKEN>"
export ADMIN_TOKEN="<choose-a-strong-local-admin-token>"  # optional; /api/admin/* fails closed if unset
docker compose up --build
```

Then open:
- `http://127.0.0.1:8765/` for the temporary two-room browser simulator.
- `http://127.0.0.1:8765/admin` for the protected local Admin UI (rooms, speaker states, separate cloud mic transmission status, pairing/controls, independent Hermes/GPT-Live diagnostics, and independent timeouts).

## Home Assistant OS Add-on & Voice PE Hardware

- **HAOS Raspberry Pi 4/5 (`aarch64`) / `amd64` Add-on:** Add `https://github.com/tarkilhk/hermes-voice-bridge` as a custom Add-on repository in Home Assistant (**Settings → Apps / Add-ons → Add-on Store → ⋮ → Repositories**), install **Hermes Voice Bridge**, configure `hermes_base_url`, `hermes_session_token`, and `admin_token`, and start it. See [hermes_voice_bridge/DOCS.md](hermes_voice_bridge/DOCS.md).
- **Home Assistant Voice Preview Edition firmware:** See [firmware/voice-pe/README.md](firmware/voice-pe/README.md) for the ESPHome `packages:` overlay (pinned to `esphome/home-assistant-voice-pe@26.12.0`), full-duplex WebSocket component, OTA flashing, and Home Assistant coexistence.

## Start here

- [Design and acceptance checks](docs/design.md) define the agreed behaviour, including interruptions, memory, room handoffs and timeouts.
- [Local admin UI](docs/admin-ui.md) specifies the protected local console (`/admin`) for managing rooms, speakers, cloud mic status, diagnostics, and timeouts.
- [Visual design guide](DESIGN.md) shows the Aurora Gold palette, room controls and microphone privacy indicators in light and dark themes.
- [Glossary](GLOSSARY.md) distinguishes a live voice connection from a room conversation.
- [Milestone 1 verification report & live runbook](docs/verification/milestone-1.md) maps every acceptance check to offline test results and provides the operator runbook for live ChatGPT subscription testing.
- [Upstream Hermes & community verification](docs/research/upstream-verification.md) audits Hermes gateway interfaces, `frameless_bidi` protocol details, and community projects.
- [Why GPT-Live speaks for Hermes](docs/adr/0001-gpt-live-speaks-for-hermes.md) explains which system handles requests.
- [Headless integration research](docs/research/headless-gpt-live.md) and [voice timing research](docs/research/voice-provider-timeouts.md) describe what upstream has demonstrated and what still needs testing.

## Privacy and access

Local wake detection does not make an active call private. During a live voice connection, GPT-Live receives audio. Neither the device nor the bridge saves permanent audio recordings. In the first release anyone within earshot could use the configured Hermes account, including its memory and permitted tools. Separate room histories do not isolate permissions. [Speaker recognition](docs/research/speaker-recognition.md) is a future option, not authentication.
