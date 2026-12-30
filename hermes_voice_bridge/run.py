#!/usr/bin/env python3
"""Unified container entrypoint for standalone Docker and Home Assistant OS Add-on.

- When ``/data/options.json`` is present (HAOS Add-on), translates Supervisor options into
  bridge environment variables and persists non-sensitive device/timeout config to
  ``/data/state.json``.
- When running standalone (no ``/data/options.json``), drops root privileges to the
  unprivileged ``bridge`` user (uid/gid 10001) and executes ``hermes-voice-bridge``
  with any passed CLI arguments.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

OPTIONS_PATH = Path(os.environ.get("HERMES_ADDON_OPTIONS_PATH", "/data/options.json"))
STATE_PATH = Path(os.environ.get("BRIDGE_STATE_PATH", "/data/state.json"))
BRIDGE_BIN = "/app/.venv/bin/hermes-voice-bridge"
BRIDGE_UID = 10001
BRIDGE_GID = 10001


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


def _drop_privileges_if_root() -> None:
    if os.geteuid() == 0:
        os.setgroups([])
        os.setgid(BRIDGE_GID)
        os.setuid(BRIDGE_UID)


def main(argv: list[str] | None = None) -> int:
    cli_args = sys.argv[1:] if argv is None else argv
    if OPTIONS_PATH.is_file():
        options = load_options()
        env = build_env(options)
        log_level = str(options.get("log_level") or "INFO").upper()
        if log_level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            log_level = "INFO"
        cmd = [BRIDGE_BIN, "--log-level", log_level, *cli_args]
        os.execve(cmd[0], cmd, env)
    else:
        _drop_privileges_if_root()
        cmd = [BRIDGE_BIN, *cli_args]
        os.execv(cmd[0], cmd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
