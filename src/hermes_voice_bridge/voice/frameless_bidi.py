"""Wire codec for GPT-Live DataChannel dialects (``frameless_bidi`` and OpenAI ``live``).

- ChatGPT subscription sessions speak ``frameless_bidi`` (``input_transcript.added``,
  ``delegation.created``, ``session.context.append`` / ``delegation.context.append``).
- OpenAI API key and Nous-credit sessions speak the OpenAI Live API ``live`` dialect
  (``session.input_transcript.delta``, ``session.delegation.created``,
  ``session.commentary.append`` / ``session.thinking.append``).

Inbound event names do not overlap across dialects, so ``decode_wire_event`` handles both
automatically; outbound encoders follow the protocol negotiated by Hermes.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from hermes_voice_bridge.errors import ProtocolViolationError

FRAMELESS_APPEND_MAX_BYTES = 500
LIVE_APPEND_MAX_CHARS = 4000
ContextChannel = Literal["speakable", "commentary"]
LiveWireProtocol = Literal["frameless_bidi", "live"]
SUPPORTED_WIRE_PROTOCOLS: frozenset[str] = frozenset({"frameless_bidi", "live"})


def parse_wire_protocol(value: Any) -> LiveWireProtocol:
    """Resolve the GPT-Live DataChannel wire dialect from Hermes's session response.

    Hermes returns ``"frameless_bidi"`` for ChatGPT subscription calls, and omits
    ``protocol`` (or returns ``"live"``) for OpenAI API key / Nous-credit Live API calls.
    Any other non-empty value raises ``ProtocolViolationError``.
    """
    if value is None or value == "" or value == "live":
        return "live"
    if value == "frameless_bidi":
        return "frameless_bidi"
    raise ProtocolViolationError(
        f"Unsupported GPT-Live wire protocol {value!r}; expected 'frameless_bidi' or 'live'"
    )


@dataclass(frozen=True, slots=True)
class SessionStartedEvent:
    """Emitted by the Voice peer when the ``frameless_bidi`` session starts."""

    session_id: str | None
    raw: dict[str, Any]


@dataclass(frozen=True, slots=True)
class InputTranscriptEvent:
    """User speech transcript fragment emitted by the Voice peer."""

    text: str
    start_ms: int | None
    end_ms: int | None
    item_id: str | None
    raw: dict[str, Any]


@dataclass(frozen=True, slots=True)
class OutputTranscriptEvent:
    """Voice spoken output transcript fragment emitted by the Voice peer."""

    text: str
    start_ms: int | None
    end_ms: int | None
    item_id: str | None
    raw: dict[str, Any]


@dataclass(frozen=True, slots=True)
class DelegationCreatedEvent:
    """Client delegation trigger from the Voice peer (carries no prompt text)."""

    delegation_id: str
    item_type: str
    target: str
    raw: dict[str, Any]


@dataclass(frozen=True, slots=True)
class WireErrorEvent:
    """Error frame emitted over the ``oai-events`` DataChannel."""

    code: str | None
    message: str
    raw: dict[str, Any]


@dataclass(frozen=True, slots=True)
class SessionClosedEvent:
    """Emitted when the Voice peer closes the live voice connection."""

    reason: str | None
    raw: dict[str, Any]


VoiceWireEvent = (
    SessionStartedEvent
    | InputTranscriptEvent
    | OutputTranscriptEvent
    | DelegationCreatedEvent
    | WireErrorEvent
    | SessionClosedEvent
)


def serialize_wire_event(event: Mapping[str, Any]) -> str:
    """Serialize a ``frameless_bidi`` event to compact UTF-8 JSON."""
    return json.dumps(event, ensure_ascii=False, separators=(",", ":"))


def chunk_utf8(text: str, max_bytes: int = FRAMELESS_APPEND_MAX_BYTES) -> list[str]:
    """Split ``text`` into non-empty chunks each strictly <= ``max_bytes`` UTF-8 bytes.

    Never splits a multi-byte UTF-8 code point.
    """
    if max_bytes < 4:
        raise ValueError(f"max_bytes must be at least 4 to fit any UTF-8 scalar, got {max_bytes}")
    if not text:
        return []

    chunks: list[str] = []
    current_chars: list[str] = []
    current_bytes = 0

    for ch in text:
        ch_bytes = len(ch.encode("utf-8"))
        if current_bytes + ch_bytes > max_bytes:
            chunks.append("".join(current_chars))
            current_chars = [ch]
            current_bytes = ch_bytes
        else:
            current_chars.append(ch)
            current_bytes += ch_bytes

    if current_chars:
        chunks.append("".join(current_chars))
    return chunks


def _build_context_append_frame(
    chunk: str,
    *,
    channel: ContextChannel,
    delegation_id: str | None,
) -> dict[str, Any]:
    content = [{"type": "input_text", "text": chunk}]
    if delegation_id is not None:
        return {
            "type": "delegation.context.append",
            "delegation_item_id": delegation_id,
            "channel": channel,
            "content": content,
        }
    return {
        "type": "session.context.append",
        "channel": channel,
        "content": content,
    }


def _json_char_utf8_len(ch: str) -> int:
    # json.dumps escapes each character independently; strip the enclosing quotes.
    return len(json.dumps(ch, ensure_ascii=False).encode("utf-8")) - 2


def encode_context_append(
    text: str,
    *,
    channel: ContextChannel,
    delegation_id: str | None = None,
    max_bytes: int = FRAMELESS_APPEND_MAX_BYTES,
) -> list[dict[str, Any]]:
    """Encode text into one or more ``frameless_bidi`` append frames.

    Every serialized JSON frame is guaranteed to be strictly <= ``max_bytes`` UTF-8 bytes
    (which also guarantees each text chunk is <= ``max_bytes`` UTF-8 bytes), with zero
    split multi-byte UTF-8 characters.
    """
    if channel not in ("speakable", "commentary"):
        raise ValueError(f"Unsupported channel: {channel!r}")
    if delegation_id == "":
        delegation_id = None
    if not text:
        return []

    empty_frame = _build_context_append_frame("", channel=channel, delegation_id=delegation_id)
    envelope_bytes = len(serialize_wire_event(empty_frame).encode("utf-8"))
    text_budget = max_bytes - envelope_bytes
    if text_budget < 6:
        raise ValueError(
            f"Append frame envelope ({envelope_bytes} bytes) leaves insufficient room "
            f"within max_bytes={max_bytes}"
        )

    frames: list[dict[str, Any]] = []
    current_chars: list[str] = []
    current_bytes = 0

    for ch in text:
        ch_bytes = _json_char_utf8_len(ch)
        if ch_bytes > text_budget:
            raise ValueError(
                f"Single character requires {ch_bytes} JSON UTF-8 bytes, exceeding budget {text_budget}"
            )
        if current_bytes + ch_bytes > text_budget:
            frames.append(
                _build_context_append_frame(
                    "".join(current_chars),
                    channel=channel,
                    delegation_id=delegation_id,
                )
            )
            current_chars = [ch]
            current_bytes = ch_bytes
        else:
            current_chars.append(ch)
            current_bytes += ch_bytes

    if current_chars:
        frames.append(
            _build_context_append_frame(
                "".join(current_chars),
                channel=channel,
                delegation_id=delegation_id,
            )
        )
    return frames


def _chunk_chars(text: str, max_chars: int = LIVE_APPEND_MAX_CHARS) -> list[str]:
    if not text:
        return []
    return [text[i : i + max_chars] for i in range(0, len(text), max_chars)]


def encode_speakable_append(
    text: str,
    delegation_id: str | None = None,
    *,
    protocol: LiveWireProtocol = "frameless_bidi",
    max_bytes: int = FRAMELESS_APPEND_MAX_BYTES,
) -> list[dict[str, Any]]:
    """Encode speakable text for the Voice to say aloud."""
    if protocol == "live":
        if delegation_id == "":
            delegation_id = None
        return [
            {
                "type": "session.commentary.append",
                "delegation_id": delegation_id,
                "content": piece,
            }
            for piece in _chunk_chars(text)
        ]
    return encode_context_append(
        text,
        channel="speakable",
        delegation_id=delegation_id,
        max_bytes=max_bytes,
    )


def encode_commentary_append(
    text: str,
    delegation_id: str | None = None,
    *,
    protocol: LiveWireProtocol = "frameless_bidi",
    max_bytes: int = FRAMELESS_APPEND_MAX_BYTES,
) -> list[dict[str, Any]]:
    """Encode quiet thinking/status commentary for the Voice."""
    if protocol == "live":
        if delegation_id == "":
            delegation_id = None
        return [
            {
                "type": "session.thinking.append",
                "delegation_id": delegation_id,
                "content": piece,
            }
            for piece in _chunk_chars(text)
        ]
    return encode_context_append(
        text,
        channel="commentary",
        delegation_id=delegation_id,
        max_bytes=max_bytes,
    )


def encode_input_audio_pause(*, protocol: LiveWireProtocol = "frameless_bidi") -> dict[str, Any]:
    """Encode a mute/pause input audio control frame."""
    if protocol == "live":
        return {"type": "session.input_audio.mute"}
    return {"type": "input_audio.pause"}


def encode_input_audio_resume(*, protocol: LiveWireProtocol = "frameless_bidi") -> dict[str, Any]:
    """Encode an unmute/resume input audio control frame."""
    if protocol == "live":
        return {"type": "session.input_audio.unmute"}
    return {"type": "input_audio.resume"}


def encode_session_close() -> dict[str, Any]:
    """Encode a graceful live voice connection close frame."""
    return {"type": "session.close"}


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _optional_str(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def decode_wire_event(raw: str | bytes | Mapping[str, Any]) -> VoiceWireEvent | None:
    """Decode an inbound ``frameless_bidi`` DataChannel event.

    Returns ``None`` for unrecognized event types or ``delegation.created`` frames
    that do not strictly satisfy ``item.type == "delegation"`` and ``item.target == "client"``.
    Raises ``ProtocolViolationError`` on malformed JSON or non-object payloads.
    """
    payload: Any
    if isinstance(raw, (str, bytes)):
        try:
            payload = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProtocolViolationError(f"Malformed frameless_bidi wire frame: {exc}") from exc
    elif isinstance(raw, Mapping):
        payload = dict(raw)
    else:
        raise ProtocolViolationError(f"Unsupported wire frame type: {type(raw).__name__}")

    if not isinstance(payload, dict):
        raise ProtocolViolationError("frameless_bidi wire frame must be a JSON object")

    event_type = payload.get("type")
    if not isinstance(event_type, str):
        raise ProtocolViolationError("frameless_bidi wire frame missing string 'type'")

    if event_type == "session.started":
        session_obj = payload.get("session")
        session_id = (
            _optional_str(session_obj.get("id"))
            if isinstance(session_obj, Mapping)
            else _optional_str(payload.get("session_id"))
        )
        return SessionStartedEvent(session_id=session_id, raw=payload)

    if event_type == "input_transcript.added":
        item = payload.get("item")
        text = item.get("text") if isinstance(item, Mapping) else None
        if not isinstance(text, str):
            return None
        item_id = _optional_str(item.get("id")) if isinstance(item, Mapping) else None
        return InputTranscriptEvent(
            text=text,
            start_ms=_optional_int(payload.get("start_ms")),
            end_ms=_optional_int(payload.get("end_ms")),
            item_id=item_id,
            raw=payload,
        )

    if event_type == "session.input_transcript.delta":
        text = payload.get("delta")
        if not isinstance(text, str):
            return None
        return InputTranscriptEvent(
            text=text,
            start_ms=_optional_int(payload.get("start_ms")),
            end_ms=_optional_int(payload.get("end_ms")),
            item_id=_optional_str(payload.get("item_id")),
            raw=payload,
        )

    if event_type == "output_transcript.added":
        item = payload.get("item")
        text = item.get("text") if isinstance(item, Mapping) else None
        if not isinstance(text, str):
            return None
        item_id = _optional_str(item.get("id")) if isinstance(item, Mapping) else None
        return OutputTranscriptEvent(
            text=text,
            start_ms=_optional_int(payload.get("start_ms")),
            end_ms=_optional_int(payload.get("end_ms")),
            item_id=item_id,
            raw=payload,
        )

    if event_type == "session.output_transcript.delta":
        text = payload.get("delta")
        if not isinstance(text, str):
            return None
        return OutputTranscriptEvent(
            text=text,
            start_ms=_optional_int(payload.get("start_ms")),
            end_ms=_optional_int(payload.get("end_ms")),
            item_id=_optional_str(payload.get("item_id")),
            raw=payload,
        )

    if event_type == "delegation.created":
        item = payload.get("item")
        if not isinstance(item, Mapping):
            return None
        item_id = _optional_str(item.get("id"))
        item_type = item.get("type")
        target = item.get("target")
        if item_type != "delegation" or target != "client" or item_id is None:
            return None
        return DelegationCreatedEvent(
            delegation_id=item_id,
            item_type=item_type,
            target=target,
            raw=payload,
        )

    if event_type == "session.delegation.created":
        deleg = payload.get("delegation")
        if not isinstance(deleg, Mapping):
            return None
        deleg_id = _optional_str(deleg.get("id"))
        raw_type = deleg.get("type")
        raw_target = deleg.get("target")
        item_type = raw_type if isinstance(raw_type, str) else "delegation"
        target = raw_target if isinstance(raw_target, str) else "client"
        if item_type != "delegation" or target != "client" or deleg_id is None:
            return None
        return DelegationCreatedEvent(
            delegation_id=deleg_id,
            item_type=item_type,
            target=target,
            raw=payload,
        )

    if event_type == "error":
        err_obj = payload.get("error")
        if isinstance(err_obj, Mapping):
            code = _optional_str(err_obj.get("code"))
            message = str(err_obj.get("message") or err_obj.get("type") or "unknown wire error")
        else:
            code = _optional_str(payload.get("code"))
            message = str(payload.get("message") or "unknown wire error")
        return WireErrorEvent(code=code, message=message, raw=payload)

    if event_type == "session.closed":
        reason = _optional_str(payload.get("reason"))
        return SessionClosedEvent(reason=reason, raw=payload)

    return None
