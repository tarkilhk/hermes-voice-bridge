# Milestone 2 Verification Report & Hardware Bring-up Runbook

**Scope:** Home Assistant Voice Preview Edition (`ESP32-S3` + `XMOS XU316`) custom ESPHome overlay, bridge-side PCM16 resampling and state persistence, multi-arch `linux/arm64` GHCR publishing, and Home Assistant OS Add-on packaging for 64-bit Raspberry Pi 4 (`rpi4-64`).

---

## 1. Automated Verification Matrix

| Area | Check | Status |
|---|---|---|
| **M2-1: Audio resampling** | Stateful `PcmStreamResampler` (`16 kHz` XMOS mic → `24 kHz` internal → `48 kHz` VPE DAC), odd-byte boundary handling, invalid rate `400` rejection | Verified offline (`tests/test_hardware_bridge_e2e.py`) |
| **M2-1: State persistence** | Atomic JSON `BRIDGE_STATE_PATH` roundtrip surviving `BridgeServer` restart; paired devices, room assignments, volume, wake sensitivity, and timeouts restored; zero secrets/transcripts written | Verified offline (`tests/test_hardware_bridge_e2e.py`) |
| **M2-1: Hardware telemetry** | `muted` telemetry propagation to `/api/admin/devices` without claiming cloud audio transmission | Verified offline (`tests/test_hardware_bridge_e2e.py`) |
| **M2-2: ESPHome firmware** | `packages:` overlay pinned to `esphome/home-assistant-voice-pe@26.12.0` + `components/hermes_voice_bridge` C++ compile against ESP-IDF 6.1.1 (`espressif/esp_websocket_client 1.9.0`) | **PASS** — `firmware.ota.bin` & `firmware.factory.bin` built cleanly (RAM 43.3%, Flash 35.6% / 64% free) |
| **M2-3: HAOS Add-on** | `/data/options.json` → bridge env translation + `/data/state.json` persistence + multi-arch `linux/amd64,linux/arm64` CI workflow | **PASS** (`tests/test_hardware_bridge_e2e.py`) |
| **Regression suite & Docker** | Full `uv run pytest -W error` + `scripts/docker_smoke_test.py` | **PASS** — **144 / 144** pytest + **5 / 5** Docker container E2E smoke checks |

---

## 2. Operator Bring-up Runbook (HAOS RPi 4 + Two Voice PEs)

### Step A — Install the Bridge Add-on on your HAOS Raspberry Pi 4 (`rpi4-64`)

1. Push `main` (or tag `v0.2.0`) so GitHub Actions publishes the multi-arch `linux/amd64,linux/arm64` image to `ghcr.io/tarkilhk/hermes-voice-bridge:latest`.
2. In Home Assistant: **Settings → Apps / Add-ons → Add-on Store → ⋮ → Repositories**, add:
   ```text
   https://github.com/tarkilhk/hermes-voice-bridge
   ```
3. Install **Hermes Voice Bridge**, open its **Configuration** tab, and set:
   - `hermes_base_url`: your unmodified `hermes gateway` URL (e.g., `https://hermes.hollinger.asia`)
   - `hermes_session_token`: your `HERMES_DASHBOARD_SESSION_TOKEN`
   - `hermes_profile`: `default`
   - `admin_token`: choose a strong secret for `/admin`
4. Start the Add-on and open **Open Web UI** (`http://<ha-ip>:8765/admin`). Confirm both **Hermes Gateway** and **GPT-Live** diagnostics show healthy.

### Step B — Flash Voice PE #1 (`10.203.222.126`) over OTA

1. Prepare local secrets (never committed):
   ```bash
   cp firmware/voice-pe/secrets.yaml.example firmware/voice-pe/secrets.yaml
   python3 -c 'import os, base64; print(base64.b64encode(os.urandom(32)).decode())'  # kitchen key
   python3 -c 'import os, base64; print(base64.b64encode(os.urandom(32)).decode())'  # office key
   ```
   Set `wifi_ssid`, `wifi_password`, `hermes_bridge_url: "ws://<ha-ip>:8765"`, and the two keys in `firmware/voice-pe/secrets.yaml`.
2. Flash unit #1 over OTA from this dev host:
   ```bash
   docker run --rm --network=host \
     -v "$(pwd)/firmware/voice-pe:/config" \
     ghcr.io/esphome/esphome:latest \
     run voice-pe-kitchen.yaml --device 10.203.222.126
   ```
3. Pair `Kitchen Voice PE` in `http://<ha-ip>:8765/admin` and assign it to room `kitchen`.
4. Add the Voice PE in Home Assistant (**Settings → Devices & Services → Add Integration → ESPHome**) using its IP and `kitchen_api_encryption_key`.

### Step C — Physical Two-Room Acceptance Checklist (`docs/admin-ui.md`)

Repeat Step B for Voice PE #2 (`voice-pe-office.yaml` → room `office`), then verify:

- [ ] Both speakers appear in `/admin`, independently report `idle` / `listening` / `thinking` / `speaking` / `offline`, and persist across Add-on restarts.
- [ ] **Cloud mic indicator accuracy:** Shows `Not sending mic audio to cloud` while idle or muted, switches to `Sending mic audio to cloud` only during an active live voice call, and returns immediately to `Not sending mic audio to cloud` on hangup or physical mute switch toggle.
- [ ] **One-breath wake & XMOS AEC barge-in:** Say wake word + request in one breath without lost first words; interrupt Hermes mid-sentence and confirm immediate playback flush without self-echo false triggers.
- [ ] **Hardware controls:** Rotary volume dial updates `/admin`; `/admin` volume slider, test audio chime, and wake-word sensitivity target only the selected speaker.
- [ ] **HA coexistence:** Home Assistant `media_player` announcement plays cleanly when idle and stops cleanly if a wake word starts a Hermes call.
- [ ] **Two-room continuity & handoff:** Speak in `kitchen`, then say `"Continue the kitchen conversation"` in `office`, then `"Go back to our previous conversation"` in `office`.
