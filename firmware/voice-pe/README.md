# Home Assistant Voice Preview Edition (VPE) Firmware Overlay

Custom ESPHome firmware overlay for the **Home Assistant Voice Preview Edition** (`ESP32-S3` + `XMOS XU316` hardware AEC).

## How it stays easy to maintain

Rather than forking Nabu Casa's 74 KB `home-assistant-voice.yaml`, [voice-pe-base.yaml](voice-pe-base.yaml) pulls upstream pinned by release tag via ESPHome `packages:` (`github://esphome/home-assistant-voice-pe/home-assistant-voice.yaml@26.12.0`).

- **Preserved from upstream:** XMOS XU316 DSP (`voice_kit` hardware AEC + beamforming), local `microWakeWord` (`Okay Nabu`, `Hey Jarvis`, `Hey Mycroft`, `stop`), Home Assistant `api:` entities, `external_media_player` announcements, Sendspin, LED ring animations, rotary volume dial, physical mute switch, and center-button factory reset.
- **Added by `components/hermes_voice_bridge`:** Full-duplex PCM16 WebSocket client connecting to `ws://<bridge>:8765/ws/device/{device_id}?in_rate=16000&out_rate=48000`, 96 KB PSRAM pre-connect ring buffer (3 s of 16 kHz audio for one-breath wake), 256 KB PSRAM downlink jitter buffer with a dedicated zero-drop playback task feeding `mixing_speaker` directly at 48 kHz, instant barge-in `playback_flush`, `playback_done` silence-timer signalling, physical mute enforcement, rotary volume/wake-sensitivity sync, and a runtime-editable `Hermes Bridge URL` entity in Home Assistant.
- **Upgrading upstream:** Bump the `@26.12.0` tag in [voice-pe-base.yaml](voice-pe-base.yaml) and recompile.

## Quick start (compile & OTA flash)

1. Copy the secrets template and fill in your Wi-Fi credentials, bridge URL, and per-device API encryption keys:
   ```bash
   cp firmware/voice-pe/secrets.yaml.example firmware/voice-pe/secrets.yaml
   python3 -c 'import os, base64; print(base64.b64encode(os.urandom(32)).decode())'  # run twice (kitchen + office)
   ```
   (`firmware/voice-pe/secrets.yaml` is gitignored and never pushed.)

2. Compile and flash OTA directly to a Voice PE already on Wi-Fi (e.g., `10.203.222.126`):
   ```bash
   docker run --rm --network=host \
     -v "$(pwd)/firmware/voice-pe:/config" \
     ghcr.io/esphome/esphome:latest \
     run voice-pe-kitchen.yaml --device 10.203.222.126
   ```
   *(If the unit has already been adopted by Home Assistant with an existing Noise key, put that key in `secrets.yaml` first so HA stays connected.)*

3. **Pair in Hermes Voice Bridge:** Open `http://<bridge-host>:8765/admin`, find `Kitchen Voice PE` under discovered devices, and pair it to room `kitchen`.

4. **Adopt in Home Assistant (optional, recommended):** Add the ESPHome integration pointing at the Voice PE's IP using the `kitchen_api_encryption_key` from `secrets.yaml`. You immediately get HA announcements (`media_player`), mute switch state, LED ring control, volume, and the `Hermes Bridge URL` text entity (letting you switch the bridge IP anytime without reflashing).

## Recovery to stock firmware

At any time, connect the Voice PE via USB-C data cable to a computer and flash the official Nabu Casa factory image from [web.esphome.io](https://web.esphome.io) or `esphome/home-assistant-voice-pe` releases.
