# Hermes Voice Bridge (Home Assistant Add-on)

Runs the standalone headless **Hermes Voice Bridge** directly on Home Assistant OS (`aarch64` / `amd64`), exposing:

- `ws://<ha-ip>:8765/ws/device/{device_id}` for Home Assistant Voice Preview Edition speakers running the `firmware/voice-pe/` ESPHome overlay.
- `http://<ha-ip>:8765/admin` for the protected local Admin Console (room assignments, live speaker states, separate cloud mic indicator, diagnostics, and independent timeouts).

## Configuration

| Option | Description |
|---|---|
| `hermes_base_url` | Base URL of your unmodified `hermes gateway` (e.g., `https://hermes.hollinger.asia`). |
| `hermes_session_token` | `HERMES_DASHBOARD_SESSION_TOKEN` from your Hermes gateway. |
| `hermes_profile` | Optional Hermes profile name (e.g., `default`). |
| `admin_token` | Strong secret protecting `/admin` and `/api/admin/*`. Leave blank to keep admin routes disabled (fail-closed). |
| `silence_timeout_s` | Post-playback silence timer for closing a live voice connection (default `15`). |
| `room_inactivity_timeout_s` | Room conversation inactivity window in seconds (default `1800` = 30 min). |
| `inject_developer_persona` | Keep `true` so GPT-Live speaks as Hermes on unmodified Hermes builds. |
| `log_level` | `DEBUG`, `INFO`, `WARNING`, or `ERROR`. |

Paired speakers, room assignments, volume/wake sensitivity, and edited timeouts are persisted in `/data/state.json` (zero transcripts, audio recordings, or credentials are written to disk).
