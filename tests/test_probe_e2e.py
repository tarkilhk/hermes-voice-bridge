"""End-to-end tests for the headless CLI feasibility probe against FakeHermesServer."""

from __future__ import annotations

import asyncio
import json
import sys

from hermes_voice_bridge.config import BridgeConfig
from hermes_voice_bridge.probe import run_probe
from tests.harness.fake_hermes import FakeHermesServer


async def test_run_probe_end_to_end_cycle() -> None:
    async with FakeHermesServer(
        token="probe-token",
        transcript_fragments=["What is the capital", "of Portugal?"],
    ) as server:
        server.default_reply_template = "The capital of Portugal is Lisbon. ({prompt})"
        cfg = BridgeConfig(
            hermes_base_url=server.base_url,
            hermes_session_token="probe-token",
        )
        report = await run_probe(cfg, room_name="Office", device_id="office-probe", clip_ms=300)

        assert report["ok"] is True
        assert report["error"] is None
        assert report["preflight"]["auth"] == "subscription"
        assert report["preflight"]["source"] == "ChatGPT subscription"
        assert report["preflight"]["available"] is True
        assert report["input_transcript"] == "What is the capital of Portugal?"
        assert report["delegation_id"]
        assert "Lisbon" in report["hermes_reply"]
        assert report["speakable_frames_sent"] >= 1
        assert "Lisbon" in report["output_transcript"]
        assert report["output_audio_frames"] >= 3
        assert report["output_audio_bytes"] > 0
        assert report["closed_cleanly"] is True

        # Verify delegation used the voice-live surface and session was detached cleanly.
        assert server.submitted_prompts[0]["surface"] == "voice-live"
        assert "Office" in server.submitted_prompts[0]["voice_context"]
        hermes_session = server.sessions[report["hermes_session_id"]]
        assert hermes_session.detached is True
        assert server.last_peer is not None
        assert server.last_peer.session_close_received is True


async def test_probe_cli_subprocess_success_and_fail_closed() -> None:
    async with FakeHermesServer(token="cli-tok") as server:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "hermes_voice_bridge.probe",
            "--base-url",
            server.base_url,
            "--token",
            "cli-tok",
            "--room",
            "Kitchen",
            "--device",
            "kitchen-cli",
            "--clip-ms",
            "260",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=20.0)
        assert proc.returncode == 0, f"stderr={stderr.decode()}"
        report = json.loads(stdout.decode("utf-8"))
        assert report["ok"] is True
        assert report["closed_cleanly"] is True
        assert report["output_audio_bytes"] > 0

        # Switch FakeHermesServer to available=False -> CLI MUST fail with exit code 1.
        server.voice_live_status["engines"]["gpt-live"]["available"] = False
        proc_fail = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "hermes_voice_bridge.probe",
            "--base-url",
            server.base_url,
            "--token",
            "cli-tok",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_fail, _ = await asyncio.wait_for(proc_fail.communicate(), timeout=15.0)
        assert proc_fail.returncode == 1
        fail_report = json.loads(stdout_fail.decode("utf-8"))
        assert fail_report["ok"] is False
        assert "SubscriptionAuthError" in (fail_report["error"] or "")
