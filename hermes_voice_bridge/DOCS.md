# Hermes Voice Bridge (Home Assistant Add-on)

Runs the standalone headless **Hermes Voice Bridge** directly on Home Assistant OS (`aarch64` / `amd64`), with:

- **Home Assistant Ingress** (`Open Web UI` / sidebar **Hermes Voice**) for all configuration, speaker pairing, room assignments, diagnostics, and timeouts in one place.
- `ws://<ha-ip>:8765/ws/device/{device_id}` for Home Assistant Voice Preview Edition speakers running `firmware/voice-pe/`.

## Add-on Configuration (Minimal Bootstrap Only)

| Option | Description |
|---|---|
| `admin_token` | Strong secret protecting the **Hermes Voice** Room Console and `/api/admin/*`. Leave blank to keep admin routes disabled (fail-closed). |
| `log_level` | `DEBUG`, `INFO`, `WARNING`, or `ERROR`. |

Everything else — **Hermes Gateway URL**, **Hermes Profile**, write-only **Hermes Session Token**, persona toggle, voice/conversation timeouts, and room speakers — is configured live inside **Hermes Voice → Options** with zero Add-on restarts. Non-sensitive settings persist in `/data/state.json` and the write-only Hermes token persists separately in `/data/hermes-secrets.json` (`0600`).
