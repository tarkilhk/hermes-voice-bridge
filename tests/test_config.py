"""Tests for BridgeConfig environment loading and validation."""

from __future__ import annotations

import pytest

from hermes_voice_bridge.config import BridgeConfig


def test_defaults_from_empty_env() -> None:
    cfg = BridgeConfig.from_env({})
    assert cfg.hermes_base_url == "http://127.0.0.1:8080"
    assert cfg.hermes_ws_base_url == "ws://127.0.0.1:8080"
    assert cfg.hermes_session_token == ""
    assert cfg.hermes_profile is None
    assert cfg.bridge_host == "127.0.0.1"
    assert cfg.bridge_port == 8765
    assert cfg.silence_timeout_s == 15.0
    assert cfg.room_inactivity_timeout_s == 1800.0
    assert cfg.inject_developer_persona is True
    assert cfg.voice_context_max_chars == 6000


def test_from_env_parses_all_fields() -> None:
    cfg = BridgeConfig.from_env(
        {
            "HERMES_BASE_URL": "https://hermes.lan:8443/",
            "HERMES_SESSION_TOKEN": "tok_secret_123",
            "HERMES_PROFILE": "household",
            "BRIDGE_HOST": "0.0.0.0",
            "BRIDGE_PORT": "9001",
            "SILENCE_TIMEOUT_S": "22.5",
            "ROOM_INACTIVITY_TIMEOUT_S": "900",
            "INJECT_DEVELOPER_PERSONA": "false",
            "VOICE_CONTEXT_MAX_CHARS": "4096",
        }
    )
    assert cfg.hermes_base_url == "https://hermes.lan:8443"
    assert cfg.hermes_ws_base_url == "wss://hermes.lan:8443"
    assert cfg.hermes_session_token == "tok_secret_123"
    assert cfg.hermes_profile == "household"
    assert cfg.bridge_host == "0.0.0.0"
    assert cfg.bridge_port == 9001
    assert cfg.silence_timeout_s == 22.5
    assert cfg.room_inactivity_timeout_s == 900.0
    assert cfg.inject_developer_persona is False
    assert cfg.voice_context_max_chars == 4096


@pytest.mark.parametrize(
    "env_override",
    [
        {"HERMES_BASE_URL": "ftp://invalid"},
        {"BRIDGE_PORT": "0"},
        {"BRIDGE_PORT": "70000"},
        {"BRIDGE_PORT": "not-an-int"},
        {"SILENCE_TIMEOUT_S": "0"},
        {"ROOM_INACTIVITY_TIMEOUT_S": "-5"},
        {"INJECT_DEVELOPER_PERSONA": "maybe"},
        {"VOICE_CONTEXT_MAX_CHARS": "0"},
    ],
)
def test_invalid_env_raises_value_error(env_override: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        BridgeConfig.from_env(env_override)
