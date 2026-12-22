"""Natural-language Handoff and Background conversation return router.

Uses Hermes's stateless ``llm.oneshot`` RPC to classify whether a spoken utterance
explicitly requests:
- a **Handoff** of an active **Room conversation** from another room into the current room, or
- returning to the current room's displaced **Background conversation**.

Contains ZERO hardcoded command vocabulary or phrase regexes. Callers must gate
invocation on ``RoomCoordinator.has_routing_candidates(current_room_id)`` so ordinary
single-room turns incur zero added latency.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from hermes_voice_bridge.errors import HermesRpcError
from hermes_voice_bridge.hermes.client import HermesClient

logger = logging.getLogger(__name__)

HandoffAction = Literal["none", "handoff", "return_background"]

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)

_ROUTING_SYSTEM_PROMPT = (
    "You classify whether a user's spoken utterance in a smart-home voice room is an explicit "
    "request to switch which Hermes Room conversation is attached to the current room.\n"
    "Respond ONLY with a JSON object of the form:\n"
    '{"action": "none" | "handoff" | "return_background", '
    '"source_room": "<room_id from other_active_rooms or null>", '
    '"follow_up_prompt": "<remaining question/request for that conversation or null>"}\n'
    "Rules:\n"
    "1. Choose \"handoff\" ONLY when the user explicitly asks to move, bring over, or continue "
    "an existing Room conversation from one of the listed other_active_rooms into the current room. "
    "Set \"source_room\" to the exact matching room_id from other_active_rooms.\n"
    "2. Choose \"return_background\" ONLY when the user explicitly asks to go back or return to "
    "this room's previous displaced Background conversation.\n"
    "3. If the user included an additional question or instruction alongside the switch request, "
    "put ONLY that follow-up request in \"follow_up_prompt\"; otherwise set \"follow_up_prompt\" to null.\n"
    "4. Choose \"none\" for all ordinary questions, commands, or ambiguous remarks — including "
    "requests that merely mention another room (for example controlling lights or checking a timer "
    "in another room) without asking to continue that room's conversation."
)


@dataclass(frozen=True, slots=True)
class HandoffDecision:
    """Structured result of natural-language Room conversation routing classification."""

    action: HandoffAction = "none"
    source_room: str | None = None
    follow_up_prompt: str | None = None


def _extract_oneshot_text(result: Mapping[str, Any]) -> str | None:
    for key in ("text", "content", "output", "response", "result"):
        val = result.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _parse_json_object(result: Mapping[str, Any]) -> dict[str, Any] | None:
    """Extract a JSON object defensively from an ``llm.oneshot`` RPC result."""
    if "action" in result and isinstance(result.get("action"), str):
        return dict(result)

    raw_text = _extract_oneshot_text(result)
    if not raw_text:
        return None

    candidates = [raw_text]
    fence_match = _JSON_FENCE_RE.search(raw_text)
    if fence_match:
        candidates.insert(0, fence_match.group(1).strip())
    start = raw_text.find("{")
    end = raw_text.rfind("}")
    if start != -1 and end > start:
        candidates.append(raw_text[start : end + 1])

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _clean_optional_str(value: Any) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned:
            return cleaned
    return None


async def classify_room_routing_intent(
    hermes: HermesClient,
    *,
    utterance: str,
    current_room_id: str,
    other_active_rooms: Sequence[str],
    has_background: bool,
    background_expired: bool = False,
) -> HandoffDecision:
    """Classify a spoken utterance for Handoff or Background conversation return via ``llm.oneshot``.

    Returns ``HandoffDecision(action="none")`` immediately without an RPC call if there are no
    routing candidates or ``utterance`` is empty, and defaults safely to ``action="none"`` on
    invalid/ambiguous LLM output or RPC errors.
    """
    cleaned_utterance = utterance.strip()
    active_others = [room.strip() for room in other_active_rooms if isinstance(room, str) and room.strip()]

    if not cleaned_utterance or (not active_others and not has_background and not background_expired):
        return HandoffDecision(action="none")

    background_status = (
        "available"
        if has_background
        else ("expired" if background_expired else "none")
    )
    prompt = (
        f"Current room: {current_room_id}\n"
        f"Other rooms with active Room conversations: {json.dumps(active_others, ensure_ascii=False)}\n"
        f"Current room Background conversation status: {background_status}\n"
        f"User utterance: {cleaned_utterance!r}\n"
        'Return JSON: {"action": "none"|"handoff"|"return_background", '
        '"source_room": "<room_id or null>", "follow_up_prompt": "<string or null>"}.'
    )

    try:
        result = await hermes.llm_oneshot(
            prompt,
            system=_ROUTING_SYSTEM_PROMPT,
            response_format={"type": "json_object"},
        )
    except (HermesRpcError, Exception) as exc:
        logger.debug("Room routing llm.oneshot failed: %s", exc)
        return HandoffDecision(action="none")

    parsed = _parse_json_object(result)
    if parsed is None:
        return HandoffDecision(action="none")

    raw_action = _clean_optional_str(parsed.get("action"))
    if raw_action is None:
        return HandoffDecision(action="none")
    action_lower = raw_action.lower()
    follow_up = _clean_optional_str(parsed.get("follow_up_prompt"))

    if action_lower == "handoff":
        raw_source = _clean_optional_str(parsed.get("source_room"))
        if raw_source is None:
            return HandoffDecision(action="none")
        # Normalize against known unexpired other active rooms; refuse ambiguous case collisions.
        if raw_source in active_others:
            matched_room = raw_source
        else:
            matches = [room for room in active_others if room.lower() == raw_source.lower()]
            if len(matches) != 1:
                return HandoffDecision(action="none")
            matched_room = matches[0]
        return HandoffDecision(
            action="handoff",
            source_room=matched_room,
            follow_up_prompt=follow_up,
        )

    if action_lower == "return_background":
        if not (has_background or background_expired):
            return HandoffDecision(action="none")
        return HandoffDecision(
            action="return_background",
            source_room=None,
            follow_up_prompt=follow_up,
        )

    return HandoffDecision(action="none")


__all__ = [
    "HandoffAction",
    "HandoffDecision",
    "classify_room_routing_intent",
]
