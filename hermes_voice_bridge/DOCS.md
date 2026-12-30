# Hermes Voice Bridge (Home Assistant Add-on)

Runs the standalone headless **Hermes Voice Bridge** directly on Home Assistant OS (`aarch64` / `amd64`), with:

- **Home Assistant Ingress** (`Open Web UI` / sidebar **Hermes Voice**) for all configuration, speaker pairing, room assignments, diagnostics, and timeouts in one place.
- `ws://<ha-ip>:8765/ws/device/{device_id}` for Home Assistant Voice Preview Edition speakers running `firmware/voice-pe/`.

## Add-on Configuration (Minimal Bootstrap Only)

| Option | Description |
|---|---|
| `admin_token` | Strong secret protecting the **Hermes Voice** Room Console and `/api/admin/*`. Leave blank to keep admin routes disabled (fail-closed). |
| `log_level` | `DEBUG`, `INFO`, `WARNING`, or `ERROR`. |

Everything else — **Hermes Gateway URL**, **Hermes Profile**, write-only **Hermes Session Token**, persona toggle, voice/conversation timeouts, room speakers, custom wake words (`Hey Alfred`, `Hey Hermes`, `Okay Nabu`, `Hey Jarvis`, `Hey Mycroft`, or uploaded `microWakeWord` v2 models), and local **Household voices** speaker recognition — is configured live inside **Hermes Voice → Options** with zero Add-on restarts. Non-sensitive settings persist in `/data/state.json`, the write-only Hermes token persists separately in `/data/hermes-secrets.json` (`0600`), and speaker recognition embeddings (never audio recordings) persist in `/data/speakers.json` (`0600`).
