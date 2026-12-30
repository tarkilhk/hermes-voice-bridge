"""Slow-delegation resilience, playback-aware silence hangup, farewells, and voice Approvals.

Implements ``ResiliencePolicy`` using:
- ``VoiceFloor`` & ``ProgressCadence`` for quiet progress updates during slow Delegations.
- A playback-aware silence timer that starts only after ``on_playback_done`` when no
  Delegation is running (or while waiting for a user reply to an Approval / Clarify prompt).
- Stateless ``llm.oneshot`` natural-language interpretation for farewells, Approvals, and
  Clarify prompts (zero hardcoded command vocabulary).
- Strict safety invariants: silence NEVER grants Approval, ambiguous replies NEVER grant
  Approval, and hanging up NEVER cancels in-flight delegated Hermes work.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from hermes_voice_bridge.config import DEFAULT_SILENCE_TIMEOUT_S, BridgeConfig
from hermes_voice_bridge.coordinator.floor import (
    DEFAULT_FIRST_PROGRESS_S,
    DEFAULT_MAX_DOUBLINGS,
    DEFAULT_PROGRESS_INTERVAL_S,
    DEFAULT_QUIET_AFTER_MOUTH_S,
    DEFAULT_QUIET_AFTER_USER_S,
    DEFAULT_USER_ACTIVE_S,
    ProgressCadence,
    VoiceFloor,
    format_hermes_status_note,
    held_note_commentary,
    progress_instruction,
)
from hermes_voice_bridge.coordinator.session import CoordinatorControl
from hermes_voice_bridge.coordinator.utterance import SettledDelegation
from hermes_voice_bridge.errors import HermesRpcError
from hermes_voice_bridge.hermes.models import HermesEvent, HermesServerRequest
from hermes_voice_bridge.voice.frameless_bidi import InputTranscriptEvent, OutputTranscriptEvent

logger = logging.getLogger(__name__)

DEFAULT_PROGRESS_POLL_INTERVAL_S = 0.25
DEFAULT_FAREWELL_SETTLE_S = 1.6
DEFAULT_FAREWELL_FALLBACK_HANGUP_S = 4.0
DEFAULT_APPROVAL_CHOICES: tuple[str, ...] = ("once", "session", "always", "deny")
ALLOWED_APPROVAL_CHOICES: frozenset[str] = frozenset(
    {"once", "session", "always", "allow", "approve", "yes"}
)
_DENY_APPROVAL_CHOICES: frozenset[str] = frozenset({"deny", "reject", "no", "cancel"})

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)

_EXPLICIT_HANGUP_RE = re.compile(
    r"^(?:(?:hey|ok|okay|alright|all right|well|thanks|thank you|please)\s+)*"
    r"(?:(?:alfred|hermes)\s*[,!]?\s*)?"
    r"(?:"
    r"hang\s*up(?:\s+(?:now|please|the\s+call|the\s+phone))?"
    r"|end\s+(?:the\s+|this\s+)?(?:call|conversation|session)"
    r"|stop\s+(?:listening|talking|now)"
    r"|disconnect(?:\s+now)?"
    r"|go\s+(?:back\s+)?to\s+sleep"
    r"|good\s*bye|bye(?:\s+bye)?|good\s*night"
    r"|see\s+y(?:ou|a)(?:\s+later)?"
    r"|that(?:'s|\s+is)\s+all(?:\s+for\s+now)?"
    r"|we(?:'re|\s+are)\s+done(?:\s+here)?"
    r"|i(?:'m|\s+am)\s+done(?:\s+talking)?"
    r"|never\s*mind\s*,?\s*(?:bye|goodbye|hang\s*up|stop)"
    r")"
    r"(?:\s+(?:alfred|hermes|now|please|thanks|thank you|for\s+now))*"
    r"[\s.!?,]*$",
    re.IGNORECASE,
)


def is_explicit_hangup_request(text: str) -> bool:
    """Return True for unmistakable standalone voice hangup/farewell phrases.

    Prevents GPT-Live from delegating "hang up" / "stop listening" / "goodbye"
    to Hermes (which has no hangup tool and would otherwise tell the user to press a button).
    """
    cleaned = " ".join(text.strip().split())
    if not cleaned or len(cleaned) > 80:
        return False
    return bool(_EXPLICIT_HANGUP_RE.fullmatch(cleaned))

_FAREWELL_SYSTEM_PROMPT = (
    "You classify whether a user's spoken utterance is asking to end the current "
    "Live voice connection (saying goodbye, signing off, asking the voice to hang up or stop listening). "
    "Respond ONLY with a JSON object: {\"farewell\": true} or {\"farewell\": false}. "
    "Return true only when the user clearly intends to end the Live voice connection now; "
    "return false for questions, requests, thanks that invite continuation, or ambiguous remarks."
)

_APPROVAL_SYSTEM_PROMPT = (
    "You map a user's spoken reply to an Approval request from the Hermes Agent onto one of the "
    "offered choices. Respond ONLY with a JSON object: "
    "{\"decision\": \"<one of the offered choices or 'ambiguous'>\"}. "
    "CRITICAL SAFETY RULE: Choose an approving option (such as once, session, or always) ONLY when "
    "the user clearly and unambiguously grants permission. Choose 'deny' when the user refuses or "
    "cancels. If the reply is hesitant, uncertain, conditional, off-topic, or unclear, you MUST "
    "return {\"decision\": \"ambiguous\"}."
)

_CLARIFY_SYSTEM_PROMPT = (
    "You extract a user's spoken answer to one or more clarification questions from the Hermes Agent. "
    "Respond ONLY with a JSON object: "
    "{\"resolved\": true, \"answers\": {\"<question_id>\": \"<concise answer>\"}} "
    "or {\"resolved\": false, \"answers\": {}} if the user did not clearly answer the question(s)."
)


@dataclass(slots=True)
class _PendingServerRequest:
    kind: Literal["approval", "clarify"]
    request_id: str
    session_id: str | None
    params: dict[str, Any]
    prompt_text: str
    choices: tuple[str, ...]
    questions: tuple[dict[str, Any], ...]
    structured_questions: bool
    execution_generation: int | None = None
    min_speech_seq: int = 0
    spoken_once: bool = False


@dataclass(slots=True)
class _CallResilienceState:
    floor: VoiceFloor
    cadence: ProgressCadence
    call_id: int | None = None
    closed: bool = False
    user_speech_seq: int = 0
    progress_wake: asyncio.Event = field(default_factory=asyncio.Event)
    progress_task: asyncio.Task[None] | None = None
    silence_task: asyncio.Task[None] | None = None
    silence_token: int = 0
    idle_user_fragments: list[str] = field(default_factory=list)
    idle_settle_task: asyncio.Task[None] | None = None
    farewell_check_task: asyncio.Task[None] | None = None
    farewell_fallback_task: asyncio.Task[None] | None = None
    pending_farewell_hangup: bool = False
    pending_request: _PendingServerRequest | None = None
    seen_request_ids: set[str] = field(default_factory=set)


def _extract_oneshot_text(result: Mapping[str, Any]) -> str | None:
    for key in ("text", "content", "output", "response", "result"):
        val = result.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _strict_json_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        out[key] = val
    return out


def _parse_strict_json_object(result: Mapping[str, Any]) -> dict[str, Any] | None:
    """Strictly parse a single JSON object with no duplicate keys or surrounding prose.

    Used for safety-critical Approval decisions so contradictory prose containing an
    affirmative JSON example or duplicate ``decision`` keys is always rejected.
    """
    if any(k in result for k in ("decision", "choice")):
        return dict(result)

    raw_text = _extract_oneshot_text(result)
    if not raw_text:
        return None

    candidate = raw_text.strip()
    fence_match = _JSON_FENCE_RE.fullmatch(candidate)
    if fence_match:
        candidate = fence_match.group(1).strip()

    try:
        parsed = json.loads(candidate, object_pairs_hook=_strict_json_pairs_hook)
    except (json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_json_object(result: Mapping[str, Any]) -> dict[str, Any] | None:
    """Extract a JSON dict from an ``llm.oneshot`` RPC result defensively."""
    # Support fake/direct structured payloads if a caller returns fields directly.
    if any(k in result for k in ("farewell", "end_connection", "hangup", "decision", "answers", "resolved")):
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


def _extract_str(params: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = params.get(key)
        if isinstance(val, str) and val.strip():
            return " ".join(val.split()).strip()
    return ""


def _extract_choices(params: Mapping[str, Any], default: tuple[str, ...]) -> tuple[str, ...]:
    for key in ("choices", "options", "allowed_decisions"):
        raw = params.get(key)
        if isinstance(raw, list):
            cleaned: list[str] = []
            for item in raw:
                if isinstance(item, str) and item.strip():
                    cleaned.append(item.strip())
                elif isinstance(item, Mapping):
                    label = _extract_str(item, ("id", "value", "label", "name"))
                    if label:
                        cleaned.append(label)
            if cleaned:
                return tuple(cleaned)
    return default


def _extract_clarify_questions(params: Mapping[str, Any]) -> tuple[tuple[dict[str, Any], ...], bool]:
    raw_questions = params.get("questions")
    if isinstance(raw_questions, list) and raw_questions:
        normalized: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_questions, start=1):
            if isinstance(item, Mapping):
                qid = _extract_str(item, ("id", "qid", "key")) or f"q{idx}"
                qtext = _extract_str(item, ("question", "prompt", "text", "label"))
                qchoices = _extract_choices(item, ())
                normalized.append({"id": qid, "question": qtext, "choices": list(qchoices)})
            elif isinstance(item, str) and item.strip():
                normalized.append({"id": f"q{idx}", "question": item.strip(), "choices": []})
        if normalized:
            return tuple(normalized), True

    single_text = _extract_str(params, ("question", "prompt", "message", "text"))
    single_choices = _extract_choices(params, ())
    qid = _extract_str(params, ("question_id", "qid", "id")) or "q1"
    return ({"id": qid, "question": single_text, "choices": list(single_choices)},), False


def _format_approval_prompt(req: _PendingServerRequest) -> str:
    detail = req.prompt_text or "proceed with the requested action"
    choices_str = ", ".join(req.choices)
    if detail.endswith("?"):
        return f"Hermes needs your approval: {detail} You can say {choices_str}."
    return f"Hermes needs your approval to {detail}. Would you like to allow {choices_str}?"


def _format_clarify_prompt(req: _PendingServerRequest) -> str:
    parts: list[str] = []
    for q in req.questions:
        text = str(q.get("question") or "").strip()
        choices = q.get("choices") or []
        if text:
            if choices:
                parts.append(f"{text} Options are {', '.join(str(c) for c in choices)}.")
            else:
                parts.append(text)
    if not parts:
        return "Hermes has a quick clarification question before continuing."
    return " ".join(parts)


class VoiceResiliencePolicy:
    """Ticket 3 ``ResiliencePolicy`` implementation for slow Delegations, silence hangup,
    natural-language farewells, and spoken Approval / Clarify handling.
    """

    def __init__(
        self,
        *,
        config: BridgeConfig | None = None,
        silence_timeout_s: float | None = None,
        first_progress_s: float = DEFAULT_FIRST_PROGRESS_S,
        progress_interval_s: float = DEFAULT_PROGRESS_INTERVAL_S,
        max_doublings: int = DEFAULT_MAX_DOUBLINGS,
        user_active_s: float = DEFAULT_USER_ACTIVE_S,
        quiet_after_mouth_s: float = DEFAULT_QUIET_AFTER_MOUTH_S,
        quiet_after_user_s: float = DEFAULT_QUIET_AFTER_USER_S,
        progress_poll_interval_s: float = DEFAULT_PROGRESS_POLL_INTERVAL_S,
        farewell_settle_s: float = DEFAULT_FAREWELL_SETTLE_S,
        farewell_fallback_hangup_s: float = DEFAULT_FAREWELL_FALLBACK_HANGUP_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        effective_silence = (
            silence_timeout_s
            if silence_timeout_s is not None
            else (config.silence_timeout_s if config is not None else DEFAULT_SILENCE_TIMEOUT_S)
        )
        if effective_silence <= 0:
            raise ValueError(f"silence_timeout_s must be positive, got {effective_silence}")
        if progress_poll_interval_s <= 0:
            raise ValueError(
                f"progress_poll_interval_s must be positive, got {progress_poll_interval_s}"
            )
        if farewell_settle_s < 0:
            raise ValueError(f"farewell_settle_s must be non-negative, got {farewell_settle_s}")
        if farewell_fallback_hangup_s <= 0:
            raise ValueError(
                f"farewell_fallback_hangup_s must be positive, got {farewell_fallback_hangup_s}"
            )

        # Validate floor/cadence parameters eagerly.
        ProgressCadence(
            first_progress_s=first_progress_s,
            progress_interval_s=progress_interval_s,
            max_doublings=max_doublings,
            clock=clock,
        )
        VoiceFloor(
            user_active_s=user_active_s,
            quiet_after_mouth_s=quiet_after_mouth_s,
            quiet_after_user_s=quiet_after_user_s,
            clock=clock,
        )

        self._silence_timeout_s = effective_silence
        self._first_progress_s = first_progress_s
        self._progress_interval_s = progress_interval_s
        self._max_doublings = max_doublings
        self._user_active_s = user_active_s
        self._quiet_after_mouth_s = quiet_after_mouth_s
        self._quiet_after_user_s = quiet_after_user_s
        self._progress_poll_interval_s = progress_poll_interval_s
        self._farewell_settle_s = farewell_settle_s
        self._farewell_fallback_hangup_s = farewell_fallback_hangup_s
        self._clock = clock

        self._states: dict[int, _CallResilienceState] = {}
        self._state: _CallResilienceState | None = None

    @property
    def silence_timeout_s(self) -> float:
        return self._silence_timeout_s

    def set_silence_timeout_s(self, value: float) -> float:
        """Update the Live voice connection silence timeout at runtime."""
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            or float(value) <= 0
        ):
            raise ValueError(f"silence_timeout_s must be positive, got {value!r}")
        self._silence_timeout_s = float(value)
        return self._silence_timeout_s

    @property
    def floor(self) -> VoiceFloor | None:
        return self._state.floor if self._state is not None else None

    @property
    def cadence(self) -> ProgressCadence | None:
        return self._state.cadence if self._state is not None else None

    def has_pending_server_request(self, call_id: int | None = None) -> bool:
        """Return True while an Approval or Clarify request is awaiting the user's spoken reply."""
        state = self._states.get(call_id) if call_id is not None else self._state
        return state is not None and not state.closed and state.pending_request is not None

    @staticmethod
    def _call_id_for(ctrl: CoordinatorControl) -> int | None:
        cid = getattr(ctrl, "call_id", None)
        return cid if isinstance(cid, int) else None

    @staticmethod
    def _has_pending_delegation(ctrl: CoordinatorControl) -> bool:
        return bool(getattr(ctrl, "has_pending_delegation", False))

    def _state_for(self, ctrl: CoordinatorControl) -> _CallResilienceState | None:
        cid = self._call_id_for(ctrl)
        state = self._states.get(cid) if cid is not None else self._state
        if state is None or state.closed:
            return None
        return state

    def _new_call_state(self, *, call_id: int | None = None) -> _CallResilienceState:
        return _CallResilienceState(
            call_id=call_id,
            floor=VoiceFloor(
                user_active_s=self._user_active_s,
                quiet_after_mouth_s=self._quiet_after_mouth_s,
                quiet_after_user_s=self._quiet_after_user_s,
                clock=self._clock,
            ),
            cadence=ProgressCadence(
                first_progress_s=self._first_progress_s,
                progress_interval_s=self._progress_interval_s,
                max_doublings=self._max_doublings,
                clock=self._clock,
            ),
        )

    async def on_connection_opened(self, ctrl: CoordinatorControl) -> None:
        cid = self._call_id_for(ctrl)
        stale_states: list[_CallResilienceState] = []
        for existing_id, existing_state in list(self._states.items()):
            if existing_id != cid:
                self._states.pop(existing_id, None)
                stale_states.append(existing_state)
        if self._state is not None and (cid is None or self._state.call_id != cid):
            if self._state not in stale_states:
                stale_states.append(self._state)

        new_state = self._new_call_state(call_id=cid)
        if cid is not None:
            self._states[cid] = new_state
        self._state = new_state

        for stale in stale_states:
            await self._cleanup_state(stale)

        # Start an initial silence timer so an accidental wake with zero speech
        # never leaves the microphone open to the cloud indefinitely.
        self._start_silence_timer(ctrl, new_state)

    async def on_connection_closed(self, ctrl: CoordinatorControl, reason: str) -> None:
        cid = self._call_id_for(ctrl)
        if cid is not None:
            state = self._states.pop(cid, None)
            if state is None:
                return
            if self._state is state:
                self._state = None
        else:
            state = self._state
            self._state = None
        if state is not None:
            # Clean up timers/tasks ONLY. Never call session.interrupt and never approve/cancel
            # any open Hermes Approval or Clarify request.
            await self._cleanup_state(state)

    async def on_session_switched(
        self, ctrl: CoordinatorControl, previous_session_id: str | None
    ) -> None:
        """Reset per-thread floor/progress/pending-request state on Handoff or Background return.

        Never approves, denies, or cancels any pending Approval/Clarify from the displaced thread;
        Hermes retains it in its originating thread.
        """
        _ = previous_session_id
        state = self._state_for(ctrl)
        if state is None:
            return
        await self._stop_progress_task(state)
        state.cadence.stop()
        state.floor.on_delegation_completed()
        self._cancel_silence_timer(state)
        self._cancel_farewell_pending(state)
        self._clear_idle_utterance(state)
        state.pending_request = None

    @staticmethod
    def _matches_active_session(ctrl: CoordinatorControl, incoming_session_id: str | None) -> bool:
        active_sid = ctrl.hermes_session_id
        stored_sid = getattr(ctrl, "stored_session_id", None)
        if not active_sid or not incoming_session_id:
            return False
        if incoming_session_id == active_sid:
            return True
        return isinstance(stored_sid, str) and incoming_session_id == stored_sid

    async def on_user_speech(self, ctrl: CoordinatorControl, event: InputTranscriptEvent) -> None:
        state = self._state_for(ctrl)
        if state is None:
            return

        state.user_speech_seq += 1

        # User activity cancels silence timeout and any pending farewell hangup.
        self._cancel_silence_timer(state)
        self._cancel_farewell_pending(state)

        delivered_note = state.floor.on_user_speech()
        if delivered_note and ctrl.active_delegation_id is not None and state.pending_request is None:
            ctrl.send_commentary(
                held_note_commentary(delivered_note),
                delegation_id=ctrl.active_delegation_id,
            )

        # Accumulate non-delegated user utterances (for farewells, or for an open server
        # request when no Delegation is active). Suppress while a delegation settle hold is pending.
        text = event.text.strip()
        if self._has_pending_delegation(ctrl):
            self._clear_idle_utterance(state)
        elif text and ctrl.active_delegation_id is None:
            state.idle_user_fragments.append(text)
            self._schedule_idle_utterance_settle(ctrl, state)

    async def on_assistant_speech(
        self, ctrl: CoordinatorControl, event: OutputTranscriptEvent
    ) -> None:
        state = self._state_for(ctrl)
        if state is None:
            return

        self._cancel_silence_timer(state)
        state.floor.on_assistant_speech()

        # If the Voice started responding directly to an idle user utterance (no active or pending
        # Delegation and no pending Approval/Clarify), classify that settled utterance now
        # so farewell detection completes before or alongside goodbye playback.
        if self._has_pending_delegation(ctrl):
            self._clear_idle_utterance(state)
        elif (
            state.idle_user_fragments
            and ctrl.active_delegation_id is None
            and state.pending_request is None
        ):
            utterance = self._pop_idle_utterance(state)
            if utterance:
                self._start_farewell_classification(ctrl, state, utterance)

    async def on_playback_done(self, ctrl: CoordinatorControl) -> None:
        state = self._state_for(ctrl)
        if state is None:
            return

        speech_seq = state.user_speech_seq
        state.floor.on_playback_done()
        state.progress_wake.set()

        # If a non-delegated utterance is still pending farewell classification, flush/await it
        # before deciding whether to hang up or start the silence timer.
        if self._has_pending_delegation(ctrl):
            self._clear_idle_utterance(state)
        elif (
            state.idle_user_fragments
            and ctrl.active_delegation_id is None
            and state.pending_request is None
        ):
            utterance = self._pop_idle_utterance(state)
            if utterance:
                self._start_farewell_classification(ctrl, state, utterance)

        if state.farewell_check_task is not None and not state.farewell_check_task.done():
            try:
                await state.farewell_check_task
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("Farewell classification task failed")

        if state.closed or state.user_speech_seq != speech_seq:
            return

        if state.pending_farewell_hangup:
            self._cancel_task_nowait(state.farewell_fallback_task)
            state.farewell_fallback_task = None
            state.pending_farewell_hangup = False
            await ctrl.hangup("user_farewell")
            return

        # While waiting for user input on an open Approval or Clarify request, transition to
        # listening and start the silence hangup timer (silence closes voice, NEVER approves).
        if state.pending_request is not None:
            await ctrl.emit_state("listening")
            self._start_silence_timer(ctrl, state)
            return

        # During an active or pending Delegation (without a pending Approval/Clarify), progress
        # updates NEVER start the silence timer.
        if ctrl.active_delegation_id is not None or self._has_pending_delegation(ctrl):
            return

        # Idle after assistant answer finished playing -> start silence hangup timer.
        self._start_silence_timer(ctrl, state)

    async def on_barge_in(self, ctrl: CoordinatorControl, *, source: str) -> None:
        state = self._state_for(ctrl)
        if state is None:
            return

        state.user_speech_seq += 1
        self._cancel_silence_timer(state)
        self._cancel_farewell_pending(state)
        state.floor.on_barge_in()
        state.progress_wake.set()

    async def on_utterance_settled(
        self,
        ctrl: CoordinatorControl,
        text: str,
        *,
        is_aside: bool,
        delegation_id: str | None,
    ) -> bool:
        state = self._state_for(ctrl)
        if state is None:
            return False

        # Any coordinator-settled utterance supersedes local idle utterance buffering.
        self._clear_idle_utterance(state)

        if state.pending_request is not None:
            # Reject speech buffered BEFORE the pending Approval/Clarify request arrived.
            if state.user_speech_seq <= state.pending_request.min_speech_seq:
                return True
            self._cancel_silence_timer(state)
            await self._handle_pending_request_reply(ctrl, state, text)
            return True

        # Intercept unmistakable hangup/farewell phrases even when GPT-Live emits a
        # Delegation (so Hermes is NEVER asked to hang up and never tells the user
        # to press a button).
        if is_explicit_hangup_request(text):
            self._cancel_silence_timer(state)
            if is_aside:
                # Hanging up during an active Delegation closes only the Live voice
                # connection without cancelling Hermes's background work.
                await ctrl.hangup("user_farewell")
                return True
            state.pending_farewell_hangup = True
            ctrl.send_speakable("Goodbye.", delegation_id=delegation_id)
            self._start_farewell_fallback_timer(ctrl, state)
            return True

        return False

    async def on_delegation_started(
        self, ctrl: CoordinatorControl, delegation: SettledDelegation
    ) -> None:
        state = self._state_for(ctrl)
        if state is None:
            return

        self._cancel_silence_timer(state)
        self._clear_idle_utterance(state)
        self._cancel_farewell_pending(state)

        await self._stop_progress_task(state)

        state.floor.on_delegation_started()
        state.cadence.start()
        state.progress_wake.clear()
        state.progress_task = asyncio.create_task(
            self._progress_loop(ctrl, state, delegation.delegation_id),
            name=f"resilience-progress-{ctrl.room_id}",
        )

    async def on_delegation_completed(
        self, ctrl: CoordinatorControl, delegation_id: str, reply_text: str
    ) -> None:
        state = self._state_for(ctrl)
        if state is None:
            return

        await self._stop_progress_task(state)
        state.cadence.stop()
        state.floor.on_delegation_completed()
        # Do NOT start the silence timer here; wait for on_playback_done.

    async def on_hermes_event(self, ctrl: CoordinatorControl, event: HermesEvent) -> None:
        state = self._state_for(ctrl)
        if state is None:
            return
        if not self._matches_active_session(ctrl, event.session_id):
            return

        if event.method in ("tool.start", "tool.progress", "tool.complete", "status.update"):
            note = format_hermes_status_note(event.method, event.params)
            if note:
                # Hold note quietly — NEVER send commentary while idle or unprompted.
                state.floor.hold_note(note)
                if state.cadence.update_status(note):
                    state.progress_wake.set()

    async def on_server_request(
        self, ctrl: CoordinatorControl, request: HermesServerRequest
    ) -> None:
        state = self._state_for(ctrl)
        if state is None:
            return

        if request.method not in ("approval", "clarify"):
            return

        if not self._matches_active_session(ctrl, request.session_id):
            return

        request_id = request.request_id or _extract_str(
            request.params, ("prompt_id", "request_id", "id")
        )
        if not request_id:
            logger.warning("Ignoring Hermes %s request without request_id", request.method)
            return

        raw_exec_gen = request.params.get("execution_generation")
        exec_gen = raw_exec_gen if isinstance(raw_exec_gen, int) else None
        active_exec_gen = ctrl.execution_generation
        if exec_gen is not None and active_exec_gen is not None and exec_gen != active_exec_gen:
            return

        if request_id in state.seen_request_ids:
            return
        state.seen_request_ids.add(request_id)

        self._cancel_silence_timer(state)
        self._cancel_farewell_pending(state)
        # Establish a clean reply boundary: discard any buffered speech captured before this request.
        self._clear_idle_utterance(state)
        clear_pending_fn = getattr(ctrl, "clear_pending_utterances", None)
        if callable(clear_pending_fn):
            clear_pending_fn()
        boundary_speech_seq = state.user_speech_seq

        if request.method == "approval":
            prompt_text = _extract_str(
                request.params,
                ("prompt", "message", "question", "description", "command", "tool"),
            )
            choices = _extract_choices(request.params, DEFAULT_APPROVAL_CHOICES)
            pending = _PendingServerRequest(
                kind="approval",
                request_id=request_id,
                session_id=request.session_id or ctrl.hermes_session_id,
                params=dict(request.params),
                prompt_text=prompt_text,
                choices=choices,
                questions=(),
                structured_questions=False,
                execution_generation=exec_gen,
                min_speech_seq=boundary_speech_seq,
            )
            spoken = _format_approval_prompt(pending)
        else:
            questions, structured = _extract_clarify_questions(request.params)
            prompt_text = _extract_str(request.params, ("prompt", "question", "message"))
            pending = _PendingServerRequest(
                kind="clarify",
                request_id=request_id,
                session_id=request.session_id or ctrl.hermes_session_id,
                params=dict(request.params),
                prompt_text=prompt_text,
                choices=(),
                questions=questions,
                structured_questions=structured,
                execution_generation=exec_gen,
                min_speech_seq=boundary_speech_seq,
            )
            spoken = _format_clarify_prompt(pending)

        state.pending_request = pending
        if not pending.spoken_once:
            pending.spoken_once = True
            ctrl.send_speakable(spoken, delegation_id=None)

    # ------------------------------------------------------------------
    # Internal helpers: progress updates, silence timer, farewells, approvals
    # ------------------------------------------------------------------

    async def _progress_loop(
        self,
        ctrl: CoordinatorControl,
        state: _CallResilienceState,
        delegation_id: str,
    ) -> None:
        try:
            while not state.closed and ctrl.active_delegation_id == delegation_id:
                state.progress_wake.clear()

                if state.pending_request is None and state.cadence.due() and state.floor.is_quiet():
                    note = state.floor.held_note
                    sent = ctrl.send_commentary(
                        progress_instruction(note),
                        delegation_id=delegation_id,
                    )
                    if sent:
                        state.cadence.mark_emitted(status=note)
                        state.floor.mark_note_delivered()

                sleep_s = self._next_progress_wait_s(state)
                try:
                    await asyncio.wait_for(state.progress_wake.wait(), timeout=sleep_s)
                except TimeoutError:
                    pass
        except asyncio.CancelledError:
            return

    def _next_progress_wait_s(self, state: _CallResilienceState) -> float:
        wait_candidates = [self._progress_poll_interval_s]
        due_in = state.cadence.time_until_due()
        if due_in is not None and due_in > 0:
            wait_candidates.append(due_in)
        quiet_in = state.floor.time_until_quiet()
        if quiet_in is not None and quiet_in > 0:
            wait_candidates.append(quiet_in)
        return max(0.01, min(wait_candidates))

    def _start_silence_timer(
        self, ctrl: CoordinatorControl, state: _CallResilienceState
    ) -> None:
        self._cancel_silence_timer(state)
        state.silence_token += 1
        token = state.silence_token
        state.silence_task = asyncio.create_task(
            self._run_silence_timer(ctrl, state, token),
            name=f"resilience-silence-{ctrl.room_id}",
        )

    async def _run_silence_timer(
        self,
        ctrl: CoordinatorControl,
        state: _CallResilienceState,
        token: int,
    ) -> None:
        try:
            await asyncio.sleep(self._silence_timeout_s)
            if state.closed or state.silence_token != token:
                return
            # Never hang up during an active Delegation unless awaiting Approval/Clarify.
            if ctrl.active_delegation_id is not None and state.pending_request is None:
                return
            await ctrl.hangup("silence_timeout")
        except asyncio.CancelledError:
            return

    def _cancel_silence_timer(self, state: _CallResilienceState) -> None:
        state.silence_token += 1
        self._cancel_task_nowait(state.silence_task)
        state.silence_task = None

    def _schedule_idle_utterance_settle(
        self, ctrl: CoordinatorControl, state: _CallResilienceState
    ) -> None:
        self._cancel_task_nowait(state.idle_settle_task)
        state.idle_settle_task = asyncio.create_task(
            self._run_idle_utterance_settle(ctrl, state),
            name=f"resilience-idle-settle-{ctrl.room_id}",
        )

    async def _run_idle_utterance_settle(
        self, ctrl: CoordinatorControl, state: _CallResilienceState
    ) -> None:
        try:
            if self._farewell_settle_s > 0:
                await asyncio.sleep(self._farewell_settle_s)
            if state.closed or ctrl.active_delegation_id is not None:
                return
            if self._has_pending_delegation(ctrl):
                self._clear_idle_utterance(state)
                return
            utterance = self._pop_idle_utterance(state)
            if not utterance:
                return
            if state.pending_request is not None:
                await self._handle_pending_request_reply(ctrl, state, utterance)
                return
            self._start_farewell_classification(ctrl, state, utterance)
        except asyncio.CancelledError:
            return

    def _pop_idle_utterance(self, state: _CallResilienceState) -> str:
        self._cancel_task_nowait(state.idle_settle_task)
        state.idle_settle_task = None
        if not state.idle_user_fragments:
            return ""
        text = " ".join(state.idle_user_fragments).strip()
        state.idle_user_fragments.clear()
        return text

    def _clear_idle_utterance(self, state: _CallResilienceState) -> None:
        self._cancel_task_nowait(state.idle_settle_task)
        state.idle_settle_task = None
        state.idle_user_fragments.clear()

    def _start_farewell_classification(
        self,
        ctrl: CoordinatorControl,
        state: _CallResilienceState,
        utterance: str,
    ) -> None:
        self._cancel_task_nowait(state.farewell_check_task)
        state.farewell_check_task = asyncio.create_task(
            self._classify_farewell(ctrl, state, utterance),
            name=f"resilience-farewell-{ctrl.room_id}",
        )

    async def _classify_farewell(
        self,
        ctrl: CoordinatorControl,
        state: _CallResilienceState,
        utterance: str,
    ) -> None:
        try:
            prompt = (
                f"Room: {ctrl.room_id}\n"
                f"User utterance: {utterance!r}\n"
                "Is the user asking to end the Live voice connection now?"
            )
            result = await ctrl.hermes.llm_oneshot(
                prompt,
                system=_FAREWELL_SYSTEM_PROMPT,
                response_format={"type": "json_object"},
            )
        except asyncio.CancelledError:
            return
        except (HermesRpcError, Exception) as exc:
            logger.debug("Farewell llm.oneshot failed: %s", exc)
            result = {}

        if (
            state.closed
            or ctrl.active_delegation_id is not None
            or self._has_pending_delegation(ctrl)
            or state.pending_request is not None
        ):
            return

        parsed = _parse_json_object(result) if isinstance(result, Mapping) else None
        is_farewell = bool(
            parsed
            and (
                parsed.get("farewell") is True
                or parsed.get("end_connection") is True
                or parsed.get("hangup") is True
            )
        )
        if not is_farewell and is_explicit_hangup_request(utterance):
            is_farewell = True
        if not is_farewell:
            return

        state.pending_farewell_hangup = True
        self._start_farewell_fallback_timer(ctrl, state)

    def _start_farewell_fallback_timer(
        self, ctrl: CoordinatorControl, state: _CallResilienceState
    ) -> None:
        self._cancel_task_nowait(state.farewell_fallback_task)
        state.farewell_fallback_task = asyncio.create_task(
            self._run_farewell_fallback(ctrl, state),
            name=f"resilience-farewell-fallback-{ctrl.room_id}",
        )

    async def _run_farewell_fallback(
        self, ctrl: CoordinatorControl, state: _CallResilienceState
    ) -> None:
        try:
            await asyncio.sleep(self._farewell_fallback_hangup_s)
            if state.closed or not state.pending_farewell_hangup:
                return
            state.pending_farewell_hangup = False
            await ctrl.hangup("user_farewell")
        except asyncio.CancelledError:
            return

    def _cancel_farewell_pending(self, state: _CallResilienceState) -> None:
        state.pending_farewell_hangup = False
        self._cancel_task_nowait(state.farewell_check_task)
        state.farewell_check_task = None
        self._cancel_task_nowait(state.farewell_fallback_task)
        state.farewell_fallback_task = None

    async def _handle_pending_request_reply(
        self,
        ctrl: CoordinatorControl,
        state: _CallResilienceState,
        user_text: str,
    ) -> None:
        pending = state.pending_request
        if pending is None or state.closed:
            return

        if pending.kind == "approval":
            await self._resolve_approval_reply(ctrl, state, pending, user_text)
        else:
            await self._resolve_clarify_reply(ctrl, state, pending, user_text)

    async def _resolve_approval_reply(
        self,
        ctrl: CoordinatorControl,
        state: _CallResilienceState,
        pending: _PendingServerRequest,
        user_text: str,
    ) -> None:
        cleaned_reply = user_text.strip()
        if not cleaned_reply or not any(ch.isalnum() for ch in cleaned_reply):
            return

        offered = list(pending.choices)
        prompt = (
            f"Approval request: {pending.prompt_text or json.dumps(pending.params, ensure_ascii=False)}\n"
            f"Offered choices: {json.dumps(offered, ensure_ascii=False)}\n"
            f"User spoken reply: {cleaned_reply!r}\n"
            "Return JSON {\"decision\": \"<choice or 'ambiguous'>\"}."
        )

        parsed: dict[str, Any] | None = None
        try:
            result = await ctrl.hermes.llm_oneshot(
                prompt,
                system=_APPROVAL_SYSTEM_PROMPT,
                response_format={"type": "json_object"},
            )
            parsed = _parse_strict_json_object(result)
        except (HermesRpcError, Exception) as exc:
            logger.warning("Approval llm.oneshot interpretation failed: %s", exc)
            parsed = None

        if (
            state.closed
            or state.pending_request is not pending
            or not self._matches_active_session(ctrl, pending.session_id)
        ):
            return

        raw_decision = None
        if parsed is not None:
            decision_values = [
                parsed[key].strip().lower()
                for key in ("decision", "choice")
                if isinstance(parsed.get(key), str) and parsed[key].strip()
            ]
            if len(set(decision_values)) == 1:
                raw_decision = decision_values[0]

        normalized_choices = {c.lower(): c for c in pending.choices}
        deny_choices = _DENY_APPROVAL_CHOICES & set(normalized_choices.keys())
        approval_choices = ALLOWED_APPROVAL_CHOICES & set(normalized_choices.keys())

        if raw_decision in deny_choices:
            chosen = normalized_choices[raw_decision]
            state.pending_request = None
            await ctrl.hermes.approval_respond(
                pending.request_id,
                False,
                session_id=pending.session_id or ctrl.hermes_session_id,
                reason=chosen,
                execution_generation=pending.execution_generation,
                choice=chosen,
            )
            if ctrl.active_delegation_id is not None:
                await ctrl.emit_state("thinking")
            return

        if raw_decision in approval_choices:
            chosen = normalized_choices[raw_decision]
            state.pending_request = None
            await ctrl.hermes.approval_respond(
                pending.request_id,
                True,
                session_id=pending.session_id or ctrl.hermes_session_id,
                reason=chosen,
                execution_generation=pending.execution_generation,
                choice=chosen,
            )
            if ctrl.active_delegation_id is not None:
                await ctrl.emit_state("thinking")
            return

        # Conservative safety rule: NEVER approve on ambiguity, error, or unparseable output.
        choices_str = ", ".join(pending.choices)
        ctrl.send_speakable(
            f"I didn't hear a clear decision for that approval. Please clearly say {choices_str}.",
            delegation_id=None,
        )

    async def _resolve_clarify_reply(
        self,
        ctrl: CoordinatorControl,
        state: _CallResilienceState,
        pending: _PendingServerRequest,
        user_text: str,
    ) -> None:
        cleaned_reply = user_text.strip()
        if not cleaned_reply or not any(ch.isalnum() for ch in cleaned_reply):
            return
        prompt = (
            f"Clarify questions: {json.dumps(list(pending.questions), ensure_ascii=False)}\n"
            f"User spoken reply: {cleaned_reply!r}\n"
            "Return JSON {\"resolved\": true|false, \"answers\": {\"<question_id>\": \"<answer>\"}}."
        )

        parsed: dict[str, Any] | None = None
        try:
            result = await ctrl.hermes.llm_oneshot(
                prompt,
                system=_CLARIFY_SYSTEM_PROMPT,
                response_format={"type": "json_object"},
            )
            parsed = _parse_json_object(result)
        except (HermesRpcError, Exception) as exc:
            logger.warning("Clarify llm.oneshot interpretation failed: %s", exc)
            parsed = None

        if (
            state.closed
            or state.pending_request is not pending
            or not self._matches_active_session(ctrl, pending.session_id)
        ):
            return

        resolved_flag = parsed.get("resolved") if parsed is not None else False
        answers_map: dict[str, str] = {}
        if parsed is not None and resolved_flag is not False:
            raw_answers = parsed.get("answers")
            if isinstance(raw_answers, Mapping):
                for qid, ans in raw_answers.items():
                    if isinstance(ans, str) and ans.strip():
                        answers_map[str(qid)] = ans.strip()
            if not answers_map:
                single = _extract_str(parsed, ("answer", "response"))
                if single and pending.questions:
                    answers_map[str(pending.questions[0]["id"])] = single

        if answers_map:
            state.pending_request = None
            if pending.structured_questions:
                response_payload = json.dumps(answers_map, ensure_ascii=False)
            else:
                first_qid = str(pending.questions[0]["id"]) if pending.questions else ""
                response_payload = answers_map.get(first_qid) or next(iter(answers_map.values()))
            await ctrl.hermes.clarify_respond(
                pending.request_id,
                response_payload,
                session_id=pending.session_id or ctrl.hermes_session_id,
                execution_generation=pending.execution_generation,
            )
            if ctrl.active_delegation_id is not None:
                await ctrl.emit_state("thinking")
            return

        ctrl.send_speakable(
            "I didn't catch a clear answer to that question. Could you repeat what you'd like?",
            delegation_id=None,
        )

    async def _stop_progress_task(self, state: _CallResilienceState) -> None:
        task = state.progress_task
        state.progress_task = None
        await self._cancel_and_await(task)

    async def _cleanup_state(self, state: _CallResilienceState) -> None:
        if state.closed:
            return
        state.closed = True
        state.silence_token += 1
        state.pending_farewell_hangup = False
        state.pending_request = None
        state.idle_user_fragments.clear()
        state.progress_wake.set()

        tasks = [
            state.progress_task,
            state.silence_task,
            state.idle_settle_task,
            state.farewell_check_task,
            state.farewell_fallback_task,
        ]
        state.progress_task = None
        state.silence_task = None
        state.idle_settle_task = None
        state.farewell_check_task = None
        state.farewell_fallback_task = None

        current = asyncio.current_task()
        to_await: list[asyncio.Task[None]] = []
        for task in tasks:
            if task is not None and task is not current and not task.done():
                task.cancel()
                to_await.append(task)
        if to_await:
            await asyncio.gather(*to_await, return_exceptions=True)

        state.cadence.stop()
        state.floor.reset()

    def _cancel_task_nowait(self, task: asyncio.Task[None] | None) -> None:
        if task is None or task.done():
            return
        if task is asyncio.current_task():
            return
        task.cancel()

    async def _cancel_and_await(self, task: asyncio.Task[None] | None) -> None:
        if task is None or task.done() or task is asyncio.current_task():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
