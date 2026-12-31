"""Protected ``/admin`` UI shell and ``/api/admin/*`` + ``/ws/admin`` HTTP/WebSocket routes."""

from __future__ import annotations

import asyncio
import base64
import binascii
import html
import json
import logging
import math
import re
import time
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from hermes_voice_bridge.admin.auth import ADMIN_COOKIE_NAME, AdminAuthManager
from hermes_voice_bridge.admin.diagnostics import AdminDiagnosticsService
from hermes_voice_bridge.coordinator.session import VoiceCoordinator
from hermes_voice_bridge.errors import (
    HermesRpcError,
    ProtocolViolationError,
    SubscriptionAuthError,
    VoiceConnectionError,
)
from hermes_voice_bridge.hermes.models import CHATGPT_LIVE_VOICES, voices_for_gpt_live_status

logger = logging.getLogger(__name__)

ADMIN_STATIC_DIR = Path(__file__).resolve().parent / "static"
_SAFE_INGRESS_PATH_RE = re.compile(r"^/[A-Za-z0-9_./-]+$")
ADMIN_AUTH_APP_KEY: web.AppKey[AdminAuthManager] = web.AppKey("admin_auth", AdminAuthManager)
ADMIN_DIAGNOSTICS_APP_KEY: web.AppKey[AdminDiagnosticsService] = web.AppKey(
    "admin_diagnostics", AdminDiagnosticsService
)


async def _read_json_object(request: web.Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except Exception:
        raise web.HTTPBadRequest(
            text='{"ok":false,"error":"invalid_json","message":"Request body must be valid JSON."}',
            content_type="application/json",
        ) from None
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(
            text='{"ok":false,"error":"invalid_payload","message":"JSON body must be an object."}',
            content_type="application/json",
        )
    return data


def _json_error(status: int, error: str, message: str) -> web.Response:
    return web.json_response(
        {"ok": False, "error": error, "message": message},
        status=status,
    )


def render_admin_index(
    request: web.Request,
    *,
    static_dir: Path = ADMIN_STATIC_DIR,
) -> web.StreamResponse:
    """Serve the local admin UI HTML, rewriting asset/API paths when behind HA Ingress."""
    index_path = static_dir / "index.html"
    if not index_path.is_file():
        raise web.HTTPNotFound(text="Admin UI not found")
    raw_ingress = request.headers.get("X-Ingress-Path", "").strip().rstrip("/")
    if (
        raw_ingress
        and ".." not in raw_ingress
        and _SAFE_INGRESS_PATH_RE.fullmatch(raw_ingress)
    ):
        safe_prefix = html.escape(raw_ingress, quote=True)
        body = index_path.read_text(encoding="utf-8")
        body = body.replace(
            "</head>",
            f'  <meta name="hvb-base-path" content="{safe_prefix}" />\n</head>',
            1,
        )
        body = body.replace('"/admin/static/', f'"{safe_prefix}/admin/static/')
        body = body.replace('"/api/admin/', f'"{safe_prefix}/api/admin/')
        return web.Response(text=body, content_type="text/html")
    return web.FileResponse(index_path)


def mount_admin_routes(
    app: web.Application,
    *,
    coordinator: VoiceCoordinator,
    auth: AdminAuthManager | None = None,
    diagnostics: AdminDiagnosticsService | None = None,
    static_dir: Path = ADMIN_STATIC_DIR,
) -> tuple[AdminAuthManager, AdminDiagnosticsService]:
    """Mount the protected local admin UI and API routes onto an existing aiohttp ``app``."""
    auth_mgr = auth or AdminAuthManager(coordinator.config.admin_token)
    diag_svc = diagnostics or AdminDiagnosticsService(
        coordinator.config,
        coordinator.hermes,
        coordinator.voice_engine,
    )
    app[ADMIN_AUTH_APP_KEY] = auth_mgr
    app[ADMIN_DIAGNOSTICS_APP_KEY] = diag_svc
    registry = coordinator.device_registry

    async def handle_admin_index(request: web.Request) -> web.StreamResponse:
        return render_admin_index(request, static_dir=static_dir)

    async def handle_auth_login(request: web.Request) -> web.Response:
        if not auth_mgr.is_configured:
            return _json_error(
                401,
                "admin_disabled",
                "Admin access is disabled because ADMIN_TOKEN is not configured.",
            )
        payload = await _read_json_object(request)
        token = payload.get("token")
        if not isinstance(token, str) or not auth_mgr.verify_token(token):
            return _json_error(401, "invalid_credentials", "Invalid admin token.")
        session_id = auth_mgr.create_session()
        resp = web.json_response({"ok": True, "authenticated": True})
        auth_mgr.set_session_cookie(resp, session_id, request=request)
        return resp

    async def handle_auth_logout(request: web.Request) -> web.Response:
        if not auth_mgr.verify_origin(request):
            return _json_error(403, "origin_mismatch", "Request origin is not allowed.")
        cookie = request.cookies.get(ADMIN_COOKIE_NAME)
        auth_mgr.revoke_session(cookie)
        resp = web.json_response({"ok": True, "authenticated": False})
        auth_mgr.clear_session_cookie(resp)
        return resp

    async def handle_auth_me(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request)
        return web.json_response({"ok": True, "authenticated": True})

    async def handle_overview(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request)
        run_diag = request.query.get("diagnostics", "1").lower() not in ("0", "false", "no")
        diag_payload = await diag_svc.run_all() if run_diag else None
        gpt_svc = (diag_payload or {}).get("services", {}).get("gpt_live") or {}
        voice_catalog = gpt_svc.get("voices") or [
            dict(v)
            for v in voices_for_gpt_live_status(
                gpt_svc.get("source"), gpt_svc.get("auth_mode")
            )
        ]
        return web.json_response(
            {
                "ok": True,
                "devices": registry.list_devices(paired=True),
                "discovered_devices": registry.list_devices(paired=False),
                "timeouts": coordinator.get_timeout_settings(),
                "hermes": coordinator.get_hermes_settings(),
                "gpt_live_voices": voice_catalog,
                "wake_words": registry.wake_word_library.list_models(),
                "speaker_recognition": coordinator.speaker_matcher.get_public_snapshot(),
                "diagnostics": diag_payload,
            }
        )

    async def handle_list_devices(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request)
        return web.json_response(
            {
                "ok": True,
                "devices": registry.list_devices(paired=True),
                "discovered_devices": registry.list_devices(paired=False),
                "all_devices": registry.list_devices(),
            }
        )

    async def handle_discover_device(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        payload = await _read_json_object(request)
        device_id = payload.get("device_id")
        if not isinstance(device_id, str) or not device_id.strip():
            return _json_error(400, "invalid_device_id", "device_id must be a non-empty string.")
        display_name = payload.get("display_name")
        if display_name is not None and not isinstance(display_name, str):
            return _json_error(400, "invalid_display_name", "display_name must be a string.")
        room_id = payload.get("room_id")
        if room_id is not None and not isinstance(room_id, str):
            return _json_error(400, "invalid_room_id", "room_id must be a string.")

        record = await registry.announce_discovered(
            device_id.strip(),
            display_name=display_name,
            room_id=room_id.strip() if isinstance(room_id, str) and room_id.strip() else None,
        )
        return web.json_response(
            {
                "ok": True,
                "device": record.to_public_dict(
                    now=registry._clock(), stale_after_s=registry.stale_after_s
                ),
            },
            status=201,
        )

    async def handle_pair_device(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        device_id = request.match_info["device_id"].strip()
        payload = await _read_json_object(request) if request.can_read_body else {}
        room_id = payload.get("room_id")
        if room_id is not None and not isinstance(room_id, str):
            return _json_error(400, "invalid_room_id", "room_id must be a string.")
        display_name = payload.get("display_name")
        if display_name is not None and not isinstance(display_name, str):
            return _json_error(400, "invalid_display_name", "display_name must be a string.")
        wake_word_id = payload.get("wake_word_id")
        if wake_word_id is not None and not isinstance(wake_word_id, str):
            return _json_error(400, "invalid_wake_word", "wake_word_id must be a string.")
        try:
            record, delivered = await coordinator.pair_device(
                device_id,
                room_id=room_id,
                display_name=display_name,
            )
            if isinstance(wake_word_id, str) and wake_word_id.strip():
                record, delivered = await registry.set_wake_word(
                    device_id, wake_word_id.strip()
                )
        except KeyError:
            return _json_error(404, "device_not_found", f"Device {device_id!r} was not found.")
        except ValueError as exc:
            return _json_error(400, "invalid_wake_word", str(exc))
        return web.json_response(
            {
                "ok": True,
                "delivered": delivered,
                "device": record.to_public_dict(
                    now=registry._clock(), stale_after_s=registry.stale_after_s
                ),
            }
        )

    async def handle_assign_room(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        device_id = request.match_info["device_id"].strip()
        payload = await _read_json_object(request)
        room_id = payload.get("room_id")
        if not isinstance(room_id, str) or not room_id.strip():
            return _json_error(400, "invalid_room_id", "room_id must be a non-empty string.")
        try:
            record, delivered = await coordinator.reassign_device_room(device_id, room_id.strip())
        except KeyError:
            return _json_error(404, "device_not_found", f"Device {device_id!r} was not found.")
        except ValueError as exc:
            return _json_error(400, "invalid_room_id", str(exc))
        return web.json_response(
            {
                "ok": True,
                "delivered": delivered,
                "device": record.to_public_dict(
                    now=registry._clock(), stale_after_s=registry.stale_after_s
                ),
            }
        )

    async def handle_set_volume(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        device_id = request.match_info["device_id"].strip()
        payload = await _read_json_object(request)
        volume = payload.get("volume")
        try:
            record, delivered = await registry.set_volume(device_id, volume)  # type: ignore[arg-type]
        except KeyError:
            return _json_error(404, "device_not_found", f"Device {device_id!r} was not found.")
        except ValueError as exc:
            return _json_error(400, "invalid_volume", str(exc))
        return web.json_response(
            {
                "ok": True,
                "delivered": delivered,
                "device": record.to_public_dict(
                    now=registry._clock(), stale_after_s=registry.stale_after_s
                ),
            }
        )

    async def handle_test_audio(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        device_id = request.match_info["device_id"].strip()
        try:
            record, delivered = await registry.play_test_audio(device_id)
        except KeyError:
            return _json_error(404, "device_not_found", f"Device {device_id!r} was not found.")
        if not delivered:
            return _json_error(
                409,
                "device_offline",
                "Speaker is offline and could not receive test audio.",
            )
        return web.json_response(
            {
                "ok": True,
                "delivered": True,
                "device": record.to_public_dict(
                    now=registry._clock(), stale_after_s=registry.stale_after_s
                ),
            }
        )

    async def handle_wake_sensitivity(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        device_id = request.match_info["device_id"].strip()
        payload = await _read_json_object(request)
        sensitivity = payload.get("wake_sensitivity")
        try:
            record, delivered = await registry.set_wake_sensitivity(
                device_id, sensitivity  # type: ignore[arg-type]
            )
        except KeyError:
            return _json_error(404, "device_not_found", f"Device {device_id!r} was not found.")
        except ValueError as exc:
            return _json_error(400, "invalid_wake_sensitivity", str(exc))
        return web.json_response(
            {
                "ok": True,
                "delivered": delivered,
                "device": record.to_public_dict(
                    now=registry._clock(), stale_after_s=registry.stale_after_s
                ),
            }
        )

    async def handle_identify_device(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        device_id = request.match_info["device_id"].strip()
        try:
            record, delivered = await registry.identify_device(device_id)
        except KeyError:
            return _json_error(404, "device_not_found", f"Device {device_id!r} was not found.")
        return web.json_response(
            {
                "ok": True,
                "delivered": delivered,
                "device": record.to_public_dict(
                    now=registry._clock(), stale_after_s=registry.stale_after_s
                ),
            }
        )

    async def handle_hangup_device(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        device_id = request.match_info["device_id"].strip()
        record = registry.get_device(device_id)
        if record is None:
            return _json_error(404, "device_not_found", f"Device {device_id!r} was not found.")
        if record.room_id:
            await coordinator.hangup(record.room_id, reason="admin_hangup", sink=record.sink)
        elif coordinator.active_room_id is not None:
            active_call = coordinator._active_call
            if active_call is not None and active_call.device_id == device_id:
                await coordinator.hangup(active_call.room_id, reason="admin_hangup")
        return web.json_response(
            {
                "ok": True,
                "device": record.to_public_dict(
                    now=registry._clock(), stale_after_s=registry.stale_after_s
                ),
            }
        )

    async def handle_set_wake_word(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        device_id = request.match_info["device_id"].strip()
        payload = await _read_json_object(request)
        wake_word_id = payload.get("wake_word_id")
        if not isinstance(wake_word_id, str) or not wake_word_id.strip():
            return _json_error(
                400, "invalid_wake_word", "wake_word_id must be a non-empty string."
            )
        try:
            record, delivered = await registry.set_wake_word(device_id, wake_word_id.strip())
        except KeyError:
            return _json_error(404, "device_not_found", f"Device {device_id!r} was not found.")
        except ValueError as exc:
            return _json_error(400, "invalid_wake_word", str(exc))
        return web.json_response(
            {
                "ok": True,
                "delivered": delivered,
                "device": record.to_public_dict(
                    now=registry._clock(), stale_after_s=registry.stale_after_s
                ),
            }
        )

    async def handle_wake_test_start(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        device_id = request.match_info["device_id"].strip()
        try:
            record, delivered = await registry.set_wake_test_mode(device_id, True)
        except KeyError:
            return _json_error(404, "device_not_found", f"Device {device_id!r} was not found.")
        return web.json_response(
            {
                "ok": True,
                "delivered": delivered,
                "device": record.to_public_dict(
                    now=registry._clock(), stale_after_s=registry.stale_after_s
                ),
            }
        )

    async def handle_wake_test_stop(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        device_id = request.match_info["device_id"].strip()
        try:
            record, delivered = await registry.set_wake_test_mode(device_id, False)
        except KeyError:
            return _json_error(404, "device_not_found", f"Device {device_id!r} was not found.")
        return web.json_response(
            {
                "ok": True,
                "delivered": delivered,
                "device": record.to_public_dict(
                    now=registry._clock(), stale_after_s=registry.stale_after_s
                ),
            }
        )

    async def handle_list_wake_words(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request)
        return web.json_response(
            {"ok": True, "wake_words": registry.wake_word_library.list_models()}
        )

    async def handle_upload_wake_word(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        payload = await _read_json_object(request)
        manifest = payload.get("manifest")
        tflite_b64 = payload.get("tflite_b64")
        model_id = payload.get("model_id")
        if not isinstance(manifest, dict):
            return _json_error(400, "invalid_manifest", "manifest must be a JSON object.")
        if not isinstance(tflite_b64, str) or not tflite_b64.strip():
            return _json_error(
                400, "invalid_tflite", "tflite_b64 must be a base64-encoded TFLite binary."
            )
        if model_id is not None and not isinstance(model_id, str):
            return _json_error(400, "invalid_model_id", "model_id must be a string.")
        try:
            info = registry.wake_word_library.add_custom_model(
                manifest=manifest,
                tflite_b64=tflite_b64,
                model_id=model_id,
            )
        except ValueError as exc:
            return _json_error(400, "invalid_wake_word_model", str(exc))
        await registry.notify_event(
            "wake_words_updated", {"wake_words": registry.wake_word_library.list_models()}
        )
        return web.json_response(
            {
                "ok": True,
                "model": info.to_public_dict(),
                "wake_words": registry.wake_word_library.list_models(),
            },
            status=201,
        )

    async def handle_delete_wake_word(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        model_id = request.match_info["model_id"].strip()
        try:
            deleted = registry.wake_word_library.delete_custom_model(model_id)
        except ValueError as exc:
            return _json_error(400, "cannot_delete_builtin", str(exc))
        if not deleted:
            return _json_error(404, "model_not_found", f"Wake word model {model_id!r} not found.")
        await registry.notify_event(
            "wake_words_updated", {"wake_words": registry.wake_word_library.list_models()}
        )
        return web.json_response(
            {"ok": True, "wake_words": registry.wake_word_library.list_models()}
        )

    async def handle_download_wake_word_tflite(request: web.Request) -> web.StreamResponse:
        model_id = request.match_info["model_id"].strip()
        blob = registry.wake_word_library.get_tflite_bytes(model_id)
        if blob is None:
            raise web.HTTPNotFound(text="Wake word model not found")
        return web.Response(body=blob, content_type="application/octet-stream")

    async def _extract_audio_from_payload(
        payload: dict[str, Any],
    ) -> tuple[bytes, int]:
        """Resolve local enrollment/test audio from either browser PCM16 or a paired Voice PE."""
        device_id = payload.get("device_id")
        if isinstance(device_id, str) and device_id.strip():
            raw_dur = payload.get("duration_ms", 3500)
            if isinstance(raw_dur, bool) or not isinstance(raw_dur, (int, float)):
                raise ValueError("duration_ms must be a number.")
            return await registry.start_local_capture(
                device_id.strip(), duration_ms=int(raw_dur)
            )

        pcm16_b64 = payload.get("pcm16_b64")
        if not isinstance(pcm16_b64, str) or not pcm16_b64.strip():
            raise ValueError("Provide either pcm16_b64 (browser audio) or device_id (speaker capture).")
        if len(pcm16_b64) > 3_000_000:
            raise ValueError("Audio payload exceeds maximum allowed size.")
        try:
            pcm_bytes = base64.b64decode(pcm16_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("pcm16_b64 is not valid base64.") from exc
        raw_rate = payload.get("sample_rate", 16000)
        if isinstance(raw_rate, bool) or not isinstance(raw_rate, int) or not (8000 <= raw_rate <= 48000):
            raise ValueError("sample_rate must be an integer between 8000 and 48000.")
        return pcm_bytes, raw_rate

    async def handle_get_speakers(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request)
        return web.json_response(
            {
                "ok": True,
                "speaker_recognition": coordinator.speaker_matcher.get_public_snapshot(),
            }
        )

    async def handle_update_speaker_settings(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        payload = await _read_json_object(request)
        enabled = payload.get("enabled")
        threshold = payload.get("threshold")
        min_speech_s = payload.get("min_speech_s")
        guest_isolation = payload.get("guest_isolation")

        if enabled is not None and not isinstance(enabled, bool):
            return _json_error(400, "invalid_enabled", "enabled must be a boolean.")
        if guest_isolation is not None and not isinstance(guest_isolation, bool):
            return _json_error(400, "invalid_guest_isolation", "guest_isolation must be a boolean.")
        for field_name, val in (("threshold", threshold), ("min_speech_s", min_speech_s)):
            if val is not None and (
                isinstance(val, bool) or not isinstance(val, (int, float))
            ):
                return _json_error(400, f"invalid_{field_name}", f"{field_name} must be a number.")

        try:
            coordinator.speaker_matcher.update_settings(
                enabled=enabled,
                threshold=float(threshold) if threshold is not None else None,
                min_speech_s=float(min_speech_s) if min_speech_s is not None else None,
                guest_isolation=guest_isolation,
            )
        except ValueError as exc:
            return _json_error(400, "invalid_speaker_settings", str(exc))

        snap = coordinator.speaker_matcher.get_public_snapshot()
        await registry.notify_event("speakers_updated", {"speaker_recognition": snap})
        return web.json_response({"ok": True, "speaker_recognition": snap})

    async def handle_upsert_speaker_member(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        payload = await _read_json_object(request)
        display_name = payload.get("display_name")
        member_id = payload.get("member_id")
        hermes_profile = payload.get("hermes_profile")

        if not isinstance(display_name, str) or not display_name.strip():
            return _json_error(400, "invalid_display_name", "display_name must be a non-empty string.")
        if member_id is not None and not isinstance(member_id, str):
            return _json_error(400, "invalid_member_id", "member_id must be a string.")
        if hermes_profile is not None and not isinstance(hermes_profile, str):
            return _json_error(400, "invalid_hermes_profile", "hermes_profile must be a string.")

        try:
            rec = coordinator.speaker_matcher.upsert_member(
                display_name=display_name,
                member_id=member_id,
                hermes_profile=hermes_profile,
            )
        except ValueError as exc:
            return _json_error(400, "invalid_member", str(exc))

        snap = coordinator.speaker_matcher.get_public_snapshot()
        await registry.notify_event("speakers_updated", {"speaker_recognition": snap})
        return web.json_response(
            {
                "ok": True,
                "member": rec.to_public_dict(),
                "speaker_recognition": snap,
            },
            status=201,
        )

    async def handle_delete_speaker_member(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        member_id = request.match_info["member_id"].strip()
        deleted = coordinator.speaker_matcher.delete_member(member_id)
        if not deleted:
            return _json_error(404, "member_not_found", f"Household member {member_id!r} not found.")
        snap = coordinator.speaker_matcher.get_public_snapshot()
        await registry.notify_event("speakers_updated", {"speaker_recognition": snap})
        return web.json_response({"ok": True, "speaker_recognition": snap})

    async def handle_clear_speaker_member(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        member_id = request.match_info["member_id"].strip()
        try:
            rec = coordinator.speaker_matcher.clear_member_samples(member_id)
        except KeyError:
            return _json_error(404, "member_not_found", f"Household member {member_id!r} not found.")
        snap = coordinator.speaker_matcher.get_public_snapshot()
        await registry.notify_event("speakers_updated", {"speaker_recognition": snap})
        return web.json_response(
            {"ok": True, "member": rec.to_public_dict(), "speaker_recognition": snap}
        )

    async def handle_enroll_speaker_sample(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        member_id = request.match_info["member_id"].strip()
        payload = await _read_json_object(request)
        try:
            pcm_bytes, sample_rate = await _extract_audio_from_payload(payload)
            rec, latency_ms = await coordinator.speaker_matcher.enroll_sample(
                member_id, pcm_bytes, sample_rate=sample_rate
            )
        except KeyError as exc:
            return _json_error(404, "not_found", str(exc))
        except ValueError as exc:
            return _json_error(400, "invalid_sample", str(exc))
        except RuntimeError as exc:
            return _json_error(409, "capture_failed", str(exc))
        snap = coordinator.speaker_matcher.get_public_snapshot()
        await registry.notify_event("speakers_updated", {"speaker_recognition": snap})
        return web.json_response(
            {
                "ok": True,
                "member": rec.to_public_dict(),
                "latency_ms": round(latency_ms, 1),
                "speaker_recognition": snap,
            }
        )

    async def handle_test_speaker_match(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        payload = await _read_json_object(request)
        try:
            pcm_bytes, sample_rate = await _extract_audio_from_payload(payload)
            match = await coordinator.speaker_matcher.identify(
                pcm_bytes, sample_rate=sample_rate, force=True
            )
        except KeyError as exc:
            return _json_error(404, "not_found", str(exc))
        except ValueError as exc:
            return _json_error(400, "invalid_sample", str(exc))
        except RuntimeError as exc:
            return _json_error(409, "capture_failed", str(exc))
        return web.json_response({"ok": True, "match": match.to_public_dict()})

    async def handle_diagnostics(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request)
        report = await diag_svc.run_all()
        return web.json_response(report)

    async def handle_get_hermes_settings(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request)
        return web.json_response({"ok": True, "hermes": coordinator.get_hermes_settings()})

    async def handle_update_hermes_settings(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        payload = await _read_json_object(request)
        url_val = payload.get("hermes_base_url")
        profile_val = payload.get("hermes_profile")
        token_val = payload.get("hermes_session_token")
        persona_val = payload.get("inject_developer_persona")
        persona_text_val = payload.get("developer_persona")

        if (
            url_val is None
            and profile_val is None
            and token_val is None
            and persona_val is None
            and persona_text_val is None
        ):
            return _json_error(
                400,
                "missing_hermes_fields",
                "Provide at least one Hermes setting to update.",
            )
        if url_val is not None and not isinstance(url_val, str):
            return _json_error(400, "invalid_hermes_url", "hermes_base_url must be a string.")
        if profile_val is not None and not isinstance(profile_val, str):
            return _json_error(400, "invalid_hermes_profile", "hermes_profile must be a string.")
        if token_val is not None and not isinstance(token_val, str):
            return _json_error(
                400, "invalid_hermes_token", "hermes_session_token must be a string."
            )
        if persona_val is not None and not isinstance(persona_val, bool):
            return _json_error(
                400,
                "invalid_inject_developer_persona",
                "inject_developer_persona must be a boolean.",
            )
        if persona_text_val is not None and not isinstance(persona_text_val, str):
            return _json_error(
                400,
                "invalid_developer_persona",
                "developer_persona must be a string.",
            )

        try:
            updated = await coordinator.update_hermes_settings(
                hermes_base_url=url_val,
                hermes_profile=profile_val,
                hermes_session_token=token_val,
                inject_developer_persona=persona_val,
                developer_persona=persona_text_val,
            )
        except ValueError as exc:
            return _json_error(400, "invalid_hermes_settings", str(exc))

        diag_svc.update_config(coordinator.config)
        run_diag = request.query.get("diagnostics", "1").lower() not in ("0", "false", "no")
        diag_payload = await diag_svc.run_all() if run_diag else None
        return web.json_response(
            {"ok": True, "hermes": updated, "diagnostics": diag_payload}
        )

    async def handle_get_gpt_live_voice(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request)
        gpt_live_diag = await diag_svc.check_gpt_live()
        voice_catalog = gpt_live_diag.get("voices") or [
            dict(v)
            for v in voices_for_gpt_live_status(
                gpt_live_diag.get("source"), gpt_live_diag.get("auth_mode")
            )
        ]
        return web.json_response(
            {
                "ok": True,
                "voice": gpt_live_diag.get("voice") or "",
                "voices": voice_catalog,
                "gpt_live": gpt_live_diag,
            }
        )

    async def handle_update_gpt_live_voice(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        payload = await _read_json_object(request)
        voice_val = payload.get("voice")
        if not isinstance(voice_val, str):
            return _json_error(
                400,
                "invalid_voice",
                "voice must be a string (a GPT-Live voice name, or blank for default).",
            )
        try:
            saved_voice = await coordinator.update_gpt_live_voice(voice_val)
        except ValueError as exc:
            return _json_error(400, "invalid_voice", str(exc))
        except HermesRpcError as exc:
            detail = diag_svc._sanitize(str(exc)) or "Failed to update voice in Hermes."
            status_code = 409 if exc.code == 409 else 502
            error_code = "hermes_config_locked" if exc.code == 409 else "hermes_config_error"
            return _json_error(status_code, error_code, detail)

        run_diag = request.query.get("diagnostics", "1").lower() not in ("0", "false", "no")
        diag_payload = await diag_svc.run_all() if run_diag else None
        gpt_svc = (diag_payload or {}).get("services", {}).get("gpt_live") or {}
        voice_catalog = gpt_svc.get("voices") or [dict(v) for v in CHATGPT_LIVE_VOICES]
        return web.json_response(
            {
                "ok": True,
                "voice": saved_voice,
                "voices": voice_catalog,
                "diagnostics": diag_payload,
            }
        )

    async def handle_preview_gpt_live_voice(request: web.Request) -> web.StreamResponse:
        auth_mgr.require_auth(request, check_origin=True)
        payload = await _read_json_object(request)
        voice_val = payload.get("voice")
        if not isinstance(voice_val, str):
            return _json_error(
                400,
                "invalid_voice",
                "voice must be a string (a GPT-Live voice name, or blank for default).",
            )
        refresh = bool(payload.get("refresh", False))
        try:
            wav_bytes, cached = await coordinator.preview_gpt_live_voice(
                voice_val, refresh=refresh
            )
        except ValueError as exc:
            return _json_error(400, "invalid_voice", str(exc))
        except SubscriptionAuthError as exc:
            detail = diag_svc._sanitize(str(exc)) or "Hermes GPT-Live voice is unavailable."
            return _json_error(503, "subscription_unavailable", detail)
        except HermesRpcError as exc:
            detail = diag_svc._sanitize(str(exc)) or "Failed to configure Hermes for voice preview."
            status_code = 409 if exc.code == 409 else 502
            error_code = "hermes_config_locked" if exc.code == 409 else "hermes_config_error"
            return _json_error(status_code, error_code, detail)
        except (VoiceConnectionError, ProtocolViolationError) as exc:
            detail = diag_svc._sanitize(str(exc)) or "Failed to generate voice preview."
            return _json_error(502, "voice_preview_failed", detail)
        return web.Response(
            body=wav_bytes,
            content_type="audio/wav",
            headers={
                "Cache-Control": "no-store",
                "X-Voice-Preview-Cached": "1" if cached else "0",
            },
        )

    async def handle_get_timeouts(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request)
        return web.json_response({"ok": True, "timeouts": coordinator.get_timeout_settings()})

    async def handle_update_timeouts(request: web.Request) -> web.Response:
        auth_mgr.require_auth(request, check_origin=True)
        payload = await _read_json_object(request)
        silence_val = payload.get("silence_timeout_s")
        inactivity_val = payload.get("room_inactivity_timeout_s")
        if silence_val is None and inactivity_val is None:
            return _json_error(
                400,
                "missing_timeout_fields",
                "Provide silence_timeout_s and/or room_inactivity_timeout_s.",
            )
        for name, val in (
            ("silence_timeout_s", silence_val),
            ("room_inactivity_timeout_s", inactivity_val),
        ):
            if val is not None and (
                isinstance(val, bool)
                or not isinstance(val, (int, float))
                or not math.isfinite(float(val))
                or float(val) <= 0
            ):
                return _json_error(400, "invalid_timeout", f"{name} must be a positive number.")
        try:
            updated = await coordinator.update_timeout_settings(
                silence_timeout_s=float(silence_val) if silence_val is not None else None,
                room_inactivity_timeout_s=(
                    float(inactivity_val) if inactivity_val is not None else None
                ),
            )
        except ValueError as exc:
            return _json_error(400, "invalid_timeout", str(exc))
        return web.json_response({"ok": True, "timeouts": updated})

    async def handle_admin_ws(request: web.Request) -> web.StreamResponse:
        session_id = auth_mgr.require_auth(request, check_origin=True)
        ws = web.WebSocketResponse(heartbeat=30.0)
        await ws.prepare(request)

        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)

        def _on_event(event: dict[str, Any]) -> None:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(event)

        unsub = registry.subscribe(_on_event)

        async def _writer() -> None:
            try:
                def _capture_cloud_states(devs: list[dict[str, Any]]) -> dict[str, str]:
                    return {str(d["device_id"]): str(d["cloud_mic_state"]) for d in devs}

                initial_all = registry.list_devices()
                last_cloud_states = _capture_cloud_states(initial_all)
                last_push_at = time.monotonic()
                await ws.send_str(
                    json.dumps(
                        {
                            "type": "snapshot",
                            "devices": [d for d in initial_all if d["paired"]],
                            "discovered_devices": [d for d in initial_all if not d["paired"]],
                            "timeouts": coordinator.get_timeout_settings(),
                        },
                        ensure_ascii=False,
                    )
                )
                poll_interval = min(1.0, max(0.2, registry.stale_after_s / 4.0))
                sending_refresh_interval = max(0.25, registry.stale_after_s / 3.0)
                while not ws.closed:
                    if session_id is not None and not auth_mgr.verify_session(session_id):
                        await ws.close(code=4401, message=b"Session expired or revoked")
                        break
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=poll_interval)
                        if ws.closed:
                            break
                        if session_id is not None and not auth_mgr.verify_session(session_id):
                            await ws.close(code=4401, message=b"Session expired or revoked")
                            break
                        if isinstance(event.get("devices"), list):
                            last_cloud_states = _capture_cloud_states(event["devices"])
                        last_push_at = time.monotonic()
                        await ws.send_str(json.dumps(event, ensure_ascii=False))
                    except TimeoutError:
                        if ws.closed:
                            break
                        if session_id is not None and not auth_mgr.verify_session(session_id):
                            await ws.close(code=4401, message=b"Session expired or revoked")
                            break
                        current_all = registry.list_devices()
                        current_cloud = _capture_cloud_states(current_all)
                        any_sending = any(s == "sending" for s in current_cloud.values())
                        refresh_due = any_sending and (
                            (time.monotonic() - last_push_at) >= sending_refresh_interval
                        )
                        if current_cloud != last_cloud_states or refresh_due:
                            last_cloud_states = current_cloud
                            last_push_at = time.monotonic()
                            await ws.send_str(
                                json.dumps(
                                    {
                                        "type": "device_updated",
                                        "devices": current_all,
                                    },
                                    ensure_ascii=False,
                                )
                            )
            except asyncio.CancelledError:
                return
            except Exception:
                return

        writer_task = asyncio.create_task(_writer(), name="admin-ws-writer")
        try:
            async for msg in ws:
                if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED):
                    break
                if msg.type == WSMsgType.ERROR:
                    break
        finally:
            unsub()
            writer_task.cancel()
            try:
                await writer_task
            except asyncio.CancelledError:
                pass
        return ws

    app.router.add_get("/admin", handle_admin_index)
    app.router.add_get("/admin/", handle_admin_index)
    if static_dir.is_dir():
        app.router.add_static("/admin/static", static_dir, show_index=False)

    app.router.add_post("/api/admin/auth/login", handle_auth_login)
    app.router.add_post("/api/admin/auth/logout", handle_auth_logout)
    app.router.add_get("/api/admin/auth/me", handle_auth_me)
    app.router.add_get("/api/admin/overview", handle_overview)
    app.router.add_get("/api/admin/devices", handle_list_devices)
    app.router.add_post("/api/admin/devices/discover", handle_discover_device)
    app.router.add_post("/api/admin/devices/{device_id}/pair", handle_pair_device)
    app.router.add_post("/api/admin/devices/{device_id}/room", handle_assign_room)
    app.router.add_post("/api/admin/devices/{device_id}/volume", handle_set_volume)
    app.router.add_post("/api/admin/devices/{device_id}/test-audio", handle_test_audio)
    app.router.add_post(
        "/api/admin/devices/{device_id}/wake-sensitivity", handle_wake_sensitivity
    )
    app.router.add_post("/api/admin/devices/{device_id}/identify", handle_identify_device)
    app.router.add_post("/api/admin/devices/{device_id}/hangup", handle_hangup_device)
    app.router.add_post("/api/admin/devices/{device_id}/wake-word", handle_set_wake_word)
    app.router.add_post(
        "/api/admin/devices/{device_id}/wake-test/start", handle_wake_test_start
    )
    app.router.add_post(
        "/api/admin/devices/{device_id}/wake-test/stop", handle_wake_test_stop
    )
    app.router.add_get("/api/admin/wake-words", handle_list_wake_words)
    app.router.add_post("/api/admin/wake-words", handle_upload_wake_word)
    app.router.add_delete("/api/admin/wake-words/{model_id}", handle_delete_wake_word)
    app.router.add_get(
        "/api/wake-words/{model_id}/model.tflite", handle_download_wake_word_tflite
    )
    app.router.add_get("/api/admin/speakers", handle_get_speakers)
    app.router.add_post("/api/admin/speakers/settings", handle_update_speaker_settings)
    app.router.add_patch("/api/admin/speakers/settings", handle_update_speaker_settings)
    app.router.add_post("/api/admin/speakers/members", handle_upsert_speaker_member)
    app.router.add_delete("/api/admin/speakers/members/{member_id}", handle_delete_speaker_member)
    app.router.add_post("/api/admin/speakers/members/{member_id}/clear", handle_clear_speaker_member)
    app.router.add_post(
        "/api/admin/speakers/members/{member_id}/enroll", handle_enroll_speaker_sample
    )
    app.router.add_post("/api/admin/speakers/test", handle_test_speaker_match)
    app.router.add_get("/api/admin/diagnostics", handle_diagnostics)
    app.router.add_get("/api/admin/settings/hermes", handle_get_hermes_settings)
    app.router.add_patch("/api/admin/settings/hermes", handle_update_hermes_settings)
    app.router.add_post("/api/admin/settings/hermes", handle_update_hermes_settings)
    app.router.add_get("/api/admin/settings/voice", handle_get_gpt_live_voice)
    app.router.add_patch("/api/admin/settings/voice", handle_update_gpt_live_voice)
    app.router.add_post("/api/admin/settings/voice", handle_update_gpt_live_voice)
    app.router.add_post("/api/admin/settings/voice/preview", handle_preview_gpt_live_voice)
    app.router.add_get("/api/admin/settings/timeouts", handle_get_timeouts)
    app.router.add_patch("/api/admin/settings/timeouts", handle_update_timeouts)
    app.router.add_post("/api/admin/settings/timeouts", handle_update_timeouts)
    app.router.add_get("/ws/admin", handle_admin_ws)

    return auth_mgr, diag_svc
