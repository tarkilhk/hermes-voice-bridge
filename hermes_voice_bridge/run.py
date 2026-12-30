#!/usr/bin/env python3
"""Home Assistant OS Add-on entrypoint translating /data/options.json into bridge env vars."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

OPTIONS_PATH = Path(os.environ.get("HERMES_ADDON_OPTIONS_PATH", "/data/options.json"))
STATE_PATH = Path(os.environ.get("BRIDGE_STATE_PATH", "/data/state.json"))


def load_options(path: Path = OPTIONS_PATH) -> dict[str, object]:
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    return raw if isinstance(raw, dict) else {}


def build_env(options: dict[str, object], base_env: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    env["BRIDGE_HOST"] = "0.0.0.0"
    env["BRIDGE_PORT"] = "8765"
    env["BRIDGE_STATE_PATH"] = str(STATE_PATH)

    mapping = {
        "hermes_base_url": "HERMES_BASE_URL",
        "hermes_session_token": "HERMES_SESSION_TOKEN",
        "hermes_profile": "HERMES_PROFILE",
        "admin_token": "ADMIN_TOKEN",
        "silence_timeout_s": "SILENCE_TIMEOUT_S",
        "room_inactivity_timeout_s": "ROOM_INACTIVITY_TIMEOUT_S",
    }
    for opt_key, env_key in mapping.items():
        val = options.get(opt_key)
        if val is not None and str(val).strip() != "":
            env[env_key] = str(val).strip()

    if "inject_developer_persona" in options:
        env["INJECT_DEVELOPER_PERSONA"] = (
            "true" if bool(options["inject_developer_persona"]) else "false"
        )

    return env


def main() -> int:
    options = load_options()
    env = build_env(options)
    log_level = str(options.get("log_level") or "INFO").upper()
    if log_level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        log_level = "INFO"

    cmd = ["/app/.venv/bin/hermes-voice-bridge", "--log-level", log_level]
    os.execve(cmd[0], cmd, env)
    return 0


if __name__ == "__main__":
    sys.exit(main())
