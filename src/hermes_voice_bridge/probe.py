"""Standalone headless CLI feasibility probe for GPT-Live subscription + Hermes delegation.

Usage:
    hermes-voice-probe [--base-url URL] [--token TOKEN] [--profile PROFILE]
    python -m hermes_voice_bridge.probe [options]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import replace
from typing import Any

import numpy as np

from hermes_voice_bridge.config import BridgeConfig
from hermes_voice_bridge.errors import BridgeError, HermesRpcError, sanitize_sensitive_text
from hermes_voice_bridge.hermes.client import HermesClient
from hermes_voice_bridge.voice.audio import generate_pcm16_tone
from hermes_voice_bridge.voice.engine import GptLiveEngine, VoiceSessionContext
from hermes_voice_bridge.voice.frameless_bidi import (
    DelegationCreatedEvent,
    InputTranscriptEvent,
    OutputTranscriptEvent,
    SessionStartedEvent,
    WireErrorEvent,
)


async def run_probe(
    config: BridgeConfig,
    *,
    room_name: str = "probe-room",
    device_id: str = "headless-probe",
    clip_ms: int = 400,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Execute one complete end-to-end headless connectivity and delegation probe.

    Returns a structured verification report dictionary.
    """
    started_at = time.monotonic()
    timings_ms: dict[str, float] = {}
    report: dict[str, Any] = {
        "ok": False,
        "room_name": room_name,
        "device_id": device_id,
        "preflight": None,
        "voice_session_id": None,
        "hermes_session_id": None,
        "input_transcript": "",
        "delegation_id": None,
        "hermes_reply": "",
        "speakable_frames_sent": 0,
        "output_transcript": "",
        "output_audio_frames": 0,
        "output_audio_bytes": 0,
        "closed_cleanly": False,
        "timings_ms": timings_ms,
        "error": None,
    }

    hermes_session_id: str | None = None
    voice_conn = None

    async with HermesClient(config, request_timeout_s=timeout_s, connect_timeout_s=timeout_s) as hermes:
        engine = GptLiveEngine(hermes, config, connect_timeout_s=timeout_s)

        try:
            # 1. Preflight subscription auth check (fail closed).
            t0 = time.monotonic()
            status = await engine.check_preflight()
            timings_ms["preflight"] = round((time.monotonic() - t0) * 1000.0, 2)
            gpt_live = status.engines["gpt-live"]
            report["preflight"] = {
                "available": gpt_live.available,
                "auth": gpt_live.auth,
                "source": gpt_live.source,
                "model": gpt_live.model,
            }

            # 2. Create Hermes room conversation session over /api/ws.
            t0 = time.monotonic()
            session_info = await hermes.session_create(
                metadata={"room_name": room_name, "device_id": device_id, "probe": True}
            )
            hermes_session_id = str(
                session_info.get("session_id") or session_info.get("stored_session_id") or ""
            )
            if not hermes_session_id:
                raise BridgeError(f"Hermes session.create returned no session_id: {session_info!r}")
            report["hermes_session_id"] = hermes_session_id
            timings_ms["hermes_session_create"] = round((time.monotonic() - t0) * 1000.0, 2)

            # 3. Connect headless WebRTC live voice connection.
            t0 = time.monotonic()
            voice_conn = await engine.connect(
                VoiceSessionContext(room_name=room_name, device_id=device_id)
            )
            report["voice_session_id"] = voice_conn.session_id
            timings_ms["webrtc_connect"] = round((time.monotonic() - t0) * 1000.0, 2)

            # 4. Push synthetic 24 kHz mono PCM16 audio clip in memory.
            clip = generate_pcm16_tone(duration_ms=clip_ms, frequency_hz=440.0, amplitude=0.3)
            voice_conn.push_input_audio(clip, pad_tail=True)

            # 5. Wait for input_transcript.added fragments and delegation.created.
            t0 = time.monotonic()
            input_fragments: list[str] = []
            delegation_id: str | None = None
            deadline = time.monotonic() + timeout_s
            while delegation_id is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out waiting for delegation.created from Voice peer")
                event = await voice_conn.next_event(timeout_s=remaining)
                if isinstance(event, SessionStartedEvent):
                    continue
                if isinstance(event, InputTranscriptEvent):
                    if event.text:
                        input_fragments.append(event.text)
                elif isinstance(event, DelegationCreatedEvent):
                    delegation_id = event.delegation_id
                elif isinstance(event, WireErrorEvent):
                    raise BridgeError(f"Voice wire error ({event.code}): {event.message}")

            input_transcript = " ".join(part.strip() for part in input_fragments if part.strip())
            report["input_transcript"] = input_transcript
            report["delegation_id"] = delegation_id
            timings_ms["delegation_trigger"] = round((time.monotonic() - t0) * 1000.0, 2)

            # 6. Delegate prompt to Hermes on the voice-live surface and stream reply.
            t0 = time.monotonic()
            reply_chunks: list[str] = []
            final_reply: str | None = None
            voice_context = f"Room: {room_name} | Device: {device_id}\nUser: {input_transcript}"

            async with hermes.subscribe_events(session_id=hermes_session_id) as event_queue:
                await hermes.prompt_submit(
                    hermes_session_id,
                    input_transcript or "Hello Hermes",
                    surface="voice-live",
                    voice_context=voice_context,
                )
                reply_deadline = time.monotonic() + timeout_s
                while final_reply is None:
                    remaining = reply_deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Timed out waiting for Hermes message.complete")
                    ev = await asyncio.wait_for(event_queue.get(), timeout=remaining)
                    if ev.method == "gateway.disconnected":
                        raise HermesRpcError("Hermes gateway WebSocket disconnected")
                    if ev.method == "message.delta":
                        delta = ev.params.get("delta") or ev.params.get("text") or ""
                        if isinstance(delta, str):
                            reply_chunks.append(delta)
                    elif ev.method == "message.complete":
                        text = ev.params.get("text")
                        final_reply = (
                            text if isinstance(text, str) and text else "".join(reply_chunks)
                        )

            hermes_reply = final_reply.strip()
            report["hermes_reply"] = hermes_reply
            timings_ms["hermes_delegation"] = round((time.monotonic() - t0) * 1000.0, 2)

            # 7. Send Hermes reply back to GPT-Live via frameless_bidi speakable append.
            t0 = time.monotonic()
            sent_frames = voice_conn.send_speakable(hermes_reply, delegation_id=delegation_id)
            report["speakable_frames_sent"] = len(sent_frames)

            # 8. Wait for both output_transcript.added and real inbound PCM16 output audio frames.
            output_fragments: list[str] = []
            audio_frames = 0
            audio_bytes = 0
            output_deadline = time.monotonic() + timeout_s

            async def _collect_output_transcript() -> None:
                while not output_fragments:
                    remaining = output_deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Timed out waiting for output_transcript.added")
                    ev = await voice_conn.next_event(timeout_s=remaining)
                    if isinstance(ev, OutputTranscriptEvent) and ev.text:
                        output_fragments.append(ev.text)
                    elif isinstance(ev, WireErrorEvent):
                        raise BridgeError(f"Voice wire error ({ev.code}): {ev.message}")

            async def _collect_output_audio() -> None:
                nonlocal audio_frames, audio_bytes
                while audio_frames < 3:
                    remaining = output_deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Timed out waiting for non-silent output PCM16 audio frames")
                    pcm = await voice_conn.next_output_audio(timeout_s=remaining)
                    if not pcm:
                        continue
                    usable = len(pcm) - (len(pcm) % 2)
                    if usable <= 0:
                        continue
                    peak = int(np.max(np.abs(np.frombuffer(pcm[:usable], dtype="<i2"))))
                    if peak <= 32:
                        continue
                    audio_frames += 1
                    audio_bytes += len(pcm)

            await asyncio.gather(_collect_output_transcript(), _collect_output_audio())
            report["output_transcript"] = " ".join(output_fragments)
            report["output_audio_frames"] = audio_frames
            report["output_audio_bytes"] = audio_bytes
            timings_ms["voice_output"] = round((time.monotonic() - t0) * 1000.0, 2)

            # 9. Graceful session.close and detach.
            await voice_conn.close()
            voice_conn = None
            await hermes.session_detach(hermes_session_id)
            hermes_session_id = None

            report["closed_cleanly"] = True
            report["ok"] = True
        except Exception as exc:
            safe_exc = sanitize_sensitive_text(str(exc), config.hermes_session_token)
            report["error"] = f"{type(exc).__name__}: {safe_exc}"
        finally:
            if voice_conn is not None:
                await voice_conn.close()
            if hermes_session_id is not None:
                try:
                    await hermes.session_detach(hermes_session_id)
                except Exception:
                    pass
            timings_ms["total"] = round((time.monotonic() - started_at) * 1000.0, 2)

    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hermes-voice-probe",
        description="Run one headless ChatGPT-subscription GPT-Live connectivity & delegation probe.",
    )
    parser.add_argument("--base-url", help="Override HERMES_BASE_URL")
    parser.add_argument("--token", help="Override HERMES_SESSION_TOKEN")
    parser.add_argument("--profile", help="Override HERMES_PROFILE")
    parser.add_argument("--room", default="probe-room", help="Simulated room name")
    parser.add_argument("--device", default="headless-probe", help="Simulated device identity")
    parser.add_argument(
        "--clip-ms",
        type=int,
        default=400,
        help="Synthetic 24 kHz PCM16 tone duration in milliseconds (default: 400)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="Per-stage timeout in seconds (default: 15.0)",
    )
    parser.add_argument(
        "--no-developer-persona",
        action="store_true",
        help="Disable prepending the developer persona item to initial history",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    config = BridgeConfig.from_env()
    updates: dict[str, Any] = {}
    if args.base_url:
        updates["hermes_base_url"] = args.base_url
    if args.token is not None:
        updates["hermes_session_token"] = args.token
    if args.profile is not None:
        updates["hermes_profile"] = args.profile
    if args.no_developer_persona:
        updates["inject_developer_persona"] = False
    if updates:
        config = replace(config, **updates)

    report = asyncio.run(
        run_probe(
            config,
            room_name=args.room,
            device_id=args.device,
            clip_ms=args.clip_ms,
            timeout_s=args.timeout,
        )
    )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
