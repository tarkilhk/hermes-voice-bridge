#!/usr/bin/env python3
"""Offline Docker container E2E smoke test for Hermes Voice Bridge.

Starts an in-process FakeHermesServer + LoopbackGptLivePeer on 127.0.0.1, launches
the built headless ``hermes-voice-bridge:dev`` Docker image with ``--network=host``,
and verifies all Milestone 1 container boundaries without touching live credentials
or external providers.

Usage:
    docker build -t hermes-voice-bridge:dev .
    uv run python scripts/docker_smoke_test.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import aiohttp
import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hermes_voice_bridge.voice.audio import generate_pcm16_tone  # noqa: E402
from tests.harness.fake_hermes import FakeHermesServer  # noqa: E402
from tests.harness.room_client import SimulatedRoomClient  # noqa: E402

AUDIO_FILE_EXTENSIONS = frozenset(
    {".wav", ".pcm", ".raw", ".ogg", ".opus", ".mp3", ".webm", ".flac", ".m4a", ".aac"}
)


def _allocate_local_port() -> int:
    """Reserve and immediately release an ephemeral localhost TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _wait_for_healthz(
    http: aiohttp.ClientSession,
    bridge_url: str,
    *,
    proc: subprocess.Popen[str],
    timeout_s: float,
) -> dict[str, Any]:
    """Poll ``GET /healthz`` until the container bridge responds 200 OK."""
    deadline = time.monotonic() + timeout_s
    last_error: str | None = None

    while time.monotonic() < deadline:
        if proc.poll() is not None:
            stdout, stderr = proc.communicate(timeout=2)
            raise RuntimeError(
                f"Bridge container exited early with code {proc.returncode}.\n"
                f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
            )
        try:
            async with http.get(
                f"{bridge_url}/healthz",
                timeout=aiohttp.ClientTimeout(total=1.5),
            ) as resp:
                if resp.status == 200:
                    payload = await resp.json()
                    if isinstance(payload, dict) and payload.get("ok") is True:
                        return payload
                    last_error = f"Unexpected /healthz JSON: {payload!r}"
                else:
                    last_error = f"HTTP {resp.status}"
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        await asyncio.sleep(0.2)

    raise TimeoutError(f"Timed out waiting for {bridge_url}/healthz ({last_error})")


def _inspect_container_filesystem(container_name: str) -> dict[str, Any]:
    """Verify zero audio files and zero stray temp files inside the running container."""
    tmp_find = subprocess.run(
        ["docker", "exec", container_name, "find", "/tmp", "-type", "f"],
        capture_output=True,
        text=True,
        check=True,
    )
    tmp_files = [line.strip() for line in tmp_find.stdout.splitlines() if line.strip()]

    app_find = subprocess.run(
        ["docker", "exec", container_name, "find", "/app", "-type", "f"],
        capture_output=True,
        text=True,
        check=True,
    )
    app_files = [line.strip() for line in app_find.stdout.splitlines() if line.strip()]
    app_audio_files = [
        path for path in app_files if Path(path).suffix.lower() in AUDIO_FILE_EXTENSIONS
    ]

    diff_proc = subprocess.run(
        ["docker", "diff", container_name],
        capture_output=True,
        text=True,
        check=True,
    )
    diff_entries = [line.strip() for line in diff_proc.stdout.splitlines() if line.strip()]
    diff_audio_entries = [
        entry
        for entry in diff_entries
        if Path(entry.split(maxsplit=1)[-1]).suffix.lower() in AUDIO_FILE_EXTENSIONS
    ]

    return {
        "tmp_files": tmp_files,
        "app_audio_files": app_audio_files,
        "docker_diff_entries": diff_entries,
        "docker_diff_audio_entries": diff_audio_entries,
    }


async def _wait_for_non_silent_audio(
    client: SimulatedRoomClient,
    *,
    min_peak: int = 500,
    timeout_s: float = 10.0,
) -> tuple[int, int]:
    """Wait until the room client receives non-silent 24 kHz s16le PCM16 audio."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        raw = b"".join(client.received_audio_chunks)
        usable = len(raw) - (len(raw) % 2)
        if usable > 0:
            samples = np.frombuffer(raw[:usable], dtype="<i2")
            peak = int(np.max(np.abs(samples)))
            if peak >= min_peak:
                return len(raw), peak
        await asyncio.sleep(0.05)
    raise TimeoutError(
        f"Timed out waiting for non-silent PCM16 downlink audio "
        f"(received_bytes={client.total_received_audio_bytes})"
    )


def _force_remove_container(container_name: str) -> None:
    """Stop and remove the smoke-test container if still present."""
    subprocess.run(
        ["docker", "rm", "-f", container_name],
        capture_output=True,
        text=True,
        check=False,
    )


async def run_docker_smoke_test(
    *,
    image: str = "hermes-voice-bridge:dev",
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Run the full offline Docker container E2E smoke test suite."""
    started_at = time.monotonic()
    token = f"offline-smoke-token-{uuid.uuid4().hex[:12]}"
    bridge_port = _allocate_local_port()
    bridge_url = f"http://127.0.0.1:{bridge_port}"
    container_name = f"hermes-voice-bridge-smoke-{uuid.uuid4().hex[:10]}"

    report: dict[str, Any] = {
        "ok": False,
        "mode": "offline-simulated",
        "image": image,
        "container_name": container_name,
        "bridge_url": bridge_url,
        "checks": {},
        "duration_s": 0.0,
    }

    proc: subprocess.Popen[str] | None = None
    kitchen: SimulatedRoomClient | None = None
    office: SimulatedRoomClient | None = None

    async with FakeHermesServer(
        token=token,
        transcript_fragments=["What is the weather", "in Lisbon today?"],
    ) as fake_hermes:
        docker_cmd = [
            "docker",
            "run",
            "--rm",
            "--name",
            container_name,
            "--network=host",
            "--read-only",
            "--tmpfs",
            "/tmp",
            "-e",
            f"HERMES_BASE_URL={fake_hermes.base_url}",
            "-e",
            f"HERMES_SESSION_TOKEN={token}",
            "-e",
            "BRIDGE_HOST=127.0.0.1",
            "-e",
            f"BRIDGE_PORT={bridge_port}",
            "-e",
            "SILENCE_TIMEOUT_S=15",
            image,
        ]

        try:
            proc = subprocess.Popen(
                docker_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            async with aiohttp.ClientSession() as http:
                # (a) GET /healthz returns 200 OK JSON.
                healthz = await _wait_for_healthz(http, bridge_url, proc=proc, timeout_s=timeout_s)
                assert healthz.get("ok") is True, f"Unexpected /healthz payload: {healthz!r}"
                assert healthz.get("status") == "ok", f"Unexpected /healthz status: {healthz!r}"
                report["checks"]["healthz"] = {
                    "ok": True,
                    "status": healthz.get("status"),
                    "state": healthz.get("state"),
                }

                # (b) GET / serves the two-room (kitchen / office) browser simulator HTML.
                async with http.get(
                    f"{bridge_url}/",
                    timeout=aiohttp.ClientTimeout(total=5.0),
                ) as resp:
                    assert resp.status == 200, f"GET / returned HTTP {resp.status}"
                    html = await resp.text()
                lower_html = html.lower()
                assert "kitchen" in lower_html and "office" in lower_html, (
                    "GET / HTML missing two-room (kitchen / office) simulator markup"
                )
                assert 'data-room-card="kitchen"' in html and 'data-room-card="office"' in html, (
                    "GET / HTML missing kitchen/office room cards"
                )
                assert "/static/app.js" in html, "GET / HTML missing /static/app.js reference"
                report["checks"]["browser_simulator_html"] = {
                    "ok": True,
                    "bytes": len(html.encode("utf-8")),
                    "rooms": ["kitchen", "office"],
                }

            # (c) Full WebSocket PCM16 kitchen wake -> pre-connect audio -> delegation to
            #     FakeHermes (surface="voice-live") -> spoken PCM16 audio -> clean hangup.
            kitchen = SimulatedRoomClient(bridge_url, "kitchen", device_id="kitchen-sim")
            await kitchen.connect()

            preconnect_pcm = generate_pcm16_tone(
                duration_ms=400,
                frequency_hz=440.0,
                amplitude=0.35,
            )
            await kitchen.wake()
            # Stream pre-connect PCM16 audio immediately in one breath before WebRTC finishes.
            await kitchen.send_audio(preconnect_pcm)

            await kitchen.wait_for_state("listening", timeout_s=timeout_s)

            # Wait for assistant transcript and non-silent spoken PCM16 audio returned via container.
            output_transcript_frame = await kitchen.wait_for_control(
                "transcript",
                predicate=lambda f: f.get("speaker") == "assistant" and bool(f.get("text")),
                timeout_s=timeout_s,
            )
            returned_audio_bytes, returned_audio_peak = await _wait_for_non_silent_audio(
                kitchen,
                timeout_s=timeout_s,
            )

            assert len(fake_hermes.status_requests) >= 1, "Expected preflight status check"
            assert len(fake_hermes.session_requests) == 1, (
                f"Expected 1 SDP session request, got {len(fake_hermes.session_requests)}"
            )
            session_req = fake_hermes.session_requests[0]
            assert session_req.history is not None and any(
                item.get("role") == "developer" for item in session_req.history
            ), "Expected developer persona item in initial session history"

            assert len(fake_hermes.submitted_prompts) == 1, (
                f"Expected 1 delegated prompt, got {len(fake_hermes.submitted_prompts)}"
            )
            prompt_rec = fake_hermes.submitted_prompts[0]
            assert prompt_rec.get("surface") == "voice-live", (
                f"Expected surface='voice-live', got {prompt_rec.get('surface')!r}"
            )
            assert "Lisbon" in str(prompt_rec.get("text", "")), (
                f"Unexpected delegated prompt text: {prompt_rec!r}"
            )
            assert "kitchen" in str(prompt_rec.get("voice_context", "")).lower(), (
                f"Expected kitchen context in voice_context: {prompt_rec!r}"
            )

            peer = fake_hermes.last_peer
            assert peer is not None, "Expected LoopbackGptLivePeer instance"
            assert peer.inbound_non_silent_frames > 0, (
                "Expected pre-connect PCM16 audio to reach LoopbackGptLivePeer"
            )
            assert "Hermes confirms:" in str(output_transcript_frame.get("text", "")), (
                f"Unexpected assistant transcript: {output_transcript_frame!r}"
            )

            # Clean hangup from kitchen.
            frame_idx = len(kitchen.all_control_frames)
            await kitchen.hangup()
            ended = await kitchen.wait_for_control(
                "session_ended",
                start_index=frame_idx,
                timeout_s=timeout_s,
            )
            await kitchen.wait_for_state("idle", start_index=frame_idx, timeout_s=timeout_s)

            # Wait briefly for peer to observe session.close frame.
            close_deadline = time.monotonic() + 5.0
            while not peer.session_close_received and time.monotonic() < close_deadline:
                await asyncio.sleep(0.05)
            assert peer.session_close_received, "Expected Voice peer to receive session.close"

            report["checks"]["kitchen_full_voice_cycle"] = {
                "ok": True,
                "delegated_surface": prompt_rec.get("surface"),
                "delegated_prompt": prompt_rec.get("text"),
                "assistant_transcript": output_transcript_frame.get("text"),
                "inbound_non_silent_frames": peer.inbound_non_silent_frames,
                "returned_audio_bytes": returned_audio_bytes,
                "returned_audio_peak": returned_audio_peak,
                "hangup_reason": ended.get("reason"),
                "peer_session_close_received": peer.session_close_received,
            }

            # (d) Unavailable check: switch FakeHermes voice-live status to available=False ->
            #     waking office must emit an alert frame and make zero new SDP session calls.
            fake_hermes.voice_live_status["engines"]["gpt-live"]["available"] = False
            sessions_before = len(fake_hermes.session_requests)

            office = SimulatedRoomClient(bridge_url, "office", device_id="office-sim")
            await office.connect()
            office_idx = len(office.all_control_frames)
            await office.wake()
            await office.send_audio(
                generate_pcm16_tone(duration_ms=200, frequency_hz=330.0, amplitude=0.25)
            )
            alert_frame = await office.wait_for_control(
                "alert",
                start_index=office_idx,
                timeout_s=timeout_s,
            )
            await office.wait_for_state("idle", start_index=office_idx, timeout_s=timeout_s)
            assert len(fake_hermes.session_requests) == sessions_before, (
                "Unavailable check violated: bridge attempted SDP session when available=False"
            )

            report["checks"]["unavailable_emits_alert"] = {
                "ok": True,
                "alert_code": alert_frame.get("code"),
                "alert_message": alert_frame.get("message"),
                "sdp_calls_during_failure": len(fake_hermes.session_requests) - sessions_before,
            }

            # (e) Confirm zero audio files written in the container filesystem.
            fs_check = _inspect_container_filesystem(container_name)
            assert not fs_check["tmp_files"], (
                f"Expected zero files in container /tmp, found: {fs_check['tmp_files']}"
            )
            assert not fs_check["app_audio_files"], (
                f"Found audio files under /app: {fs_check['app_audio_files']}"
            )
            assert not fs_check["docker_diff_audio_entries"], (
                f"Found audio files in docker diff: {fs_check['docker_diff_audio_entries']}"
            )
            report["checks"]["zero_audio_files_in_container"] = {
                "ok": True,
                "tmp_files": len(fs_check["tmp_files"]),
                "app_audio_files": len(fs_check["app_audio_files"]),
                "docker_diff_entries": len(fs_check["docker_diff_entries"]),
            }

            report["ok"] = True
        except Exception as exc:
            report["error"] = f"{type(exc).__name__}: {exc}"
            logs = subprocess.run(
                ["docker", "logs", container_name],
                capture_output=True,
                text=True,
                check=False,
            )
            if logs.stdout or logs.stderr:
                report["container_logs"] = (logs.stdout + "\n" + logs.stderr).strip()
            report["debug"] = {
                "status_requests": len(fake_hermes.status_requests),
                "session_requests": len(fake_hermes.session_requests),
                "submitted_prompts": fake_hermes.submitted_prompts,
                "kitchen_states": kitchen.states if kitchen else [],
                "kitchen_alerts": kitchen.alerts if kitchen else [],
                "kitchen_transcripts": kitchen.transcripts if kitchen else [],
                "kitchen_audio_bytes": kitchen.total_received_audio_bytes if kitchen else 0,
                "peer_inbound_frames": fake_hermes.last_peer.inbound_audio_frames if fake_hermes.last_peer else 0,
                "peer_inbound_non_silent": fake_hermes.last_peer.inbound_non_silent_frames if fake_hermes.last_peer else 0,
                "peer_events": fake_hermes.last_peer.received_events if fake_hermes.last_peer else [],
            }
            return report
        finally:
            if office is not None:
                await office.close()
            if kitchen is not None:
                await kitchen.close()
            _force_remove_container(container_name)
            if proc is not None:
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            report["duration_s"] = round(time.monotonic() - started_at, 2)

    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="docker_smoke_test",
        description="Run the offline Docker container E2E smoke test for Hermes Voice Bridge.",
    )
    parser.add_argument(
        "--image",
        default="hermes-voice-bridge:dev",
        help="Docker image tag to test (default: hermes-voice-bridge:dev)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        help="Per-stage timeout in seconds (default: 20.0)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    report = asyncio.run(run_docker_smoke_test(image=args.image, timeout_s=args.timeout))
    stream = sys.stdout if report.get("ok") else sys.stderr
    print(json.dumps(report, indent=2, ensure_ascii=False), file=stream)
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
