"""Local CPU-only Household Speaker Recognition using sherpa-onnx embeddings.

Design invariants (see ``GLOSSARY.md``, ``docs/design.md``, ``docs/research/speaker-recognition.md``):
- Stores ONLY normalized voice embedding vectors per **Household member** in a 0600 JSON file;
  raw PCM audio is discarded immediately after embedding extraction (zero permanent recordings).
- **Speaker recognition** is an acoustic estimate for personalization and optional **Guest access**
  routing — it is NEVER authentication and NEVER grants **Approval**.
- Uses a clean ``SpeakerEmbeddingBackend`` seam so offline unit/E2E tests require zero network
  downloads while production runs ``sherpa-onnx`` CPU inference on ``amd64`` and ``aarch64`` (RPi 4).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import tempfile
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import numpy as np

logger = logging.getLogger(__name__)

DEFAULT_SPEAKER_MODEL_NAME = "nemo_en_speakerverification_speakernet.onnx"
DEFAULT_SPEAKER_MODEL_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
    "speaker-recongition-models/nemo_en_speakerverification_speakernet.onnx"
)
MIN_SPEAKER_MODEL_BYTES = 1_000_000  # sanity floor against truncated HTML error responses

SPEAKERS_SCHEMA_VERSION = 1
MAX_SAMPLES_PER_MEMBER = 12
MIN_ENROLL_DURATION_S = 0.5
MAX_ENROLL_DURATION_S = 15.0
MIN_SPEECH_RMS = 120.0  # int16 RMS floor to reject pure silence
_SAFE_MEMBER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


def slugify_member_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug[:48]


def _pcm16_rms(pcm16_bytes: bytes) -> float:
    usable = len(pcm16_bytes) - (len(pcm16_bytes) % 2)
    if usable <= 0:
        return 0.0
    samples = np.frombuffer(pcm16_bytes[:usable], dtype="<i2").astype(np.float64)
    return float(np.sqrt(np.mean(samples * samples)))


def _normalize_vector(vec: np.ndarray) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(arr))
    if not math.isfinite(norm) or norm <= 1e-12:
        raise ValueError("Extracted speaker embedding has zero norm.")
    return arr / norm


class SpeakerEmbeddingBackend(Protocol):
    """Protocol abstracting voice embedding extraction from PCM16 mono audio."""

    @property
    def model_name(self) -> str: ...

    @property
    def is_ready(self) -> bool: ...

    async def ensure_ready(self) -> None: ...

    async def extract_embedding(self, pcm16_bytes: bytes, sample_rate: int = 16000) -> np.ndarray: ...


class SherpaOnnxEmbeddingBackend:
    """CPU-only ``sherpa-onnx`` speaker embedding extractor with lazy model download."""

    def __init__(
        self,
        *,
        models_dir: str | Path | None = None,
        model_name: str = DEFAULT_SPEAKER_MODEL_NAME,
        model_url: str = DEFAULT_SPEAKER_MODEL_URL,
        num_threads: int = 1,
    ) -> None:
        self._models_dir = Path(models_dir) if models_dir is not None else Path("/tmp/hvb-models")
        self._model_name = model_name
        self._model_url = model_url
        self._num_threads = max(1, int(num_threads))
        self._extractor: Any = None
        self._init_lock = asyncio.Lock()

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def model_path(self) -> Path:
        return self._models_dir / self._model_name

    @property
    def is_ready(self) -> bool:
        return self._extractor is not None or (
            self.model_path.is_file() and self.model_path.stat().st_size >= MIN_SPEAKER_MODEL_BYTES
        )

    def _download_model_sync(self) -> Path:
        path = self.model_path
        if path.is_file() and path.stat().st_size >= MIN_SPEAKER_MODEL_BYTES:
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        logger.info("Downloading speaker recognition model %s ...", self._model_name)
        tmp_path: str | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                prefix=f".{self._model_name}.", suffix=".tmp", dir=str(path.parent)
            )
            os.close(fd)
            urllib.request.urlretrieve(self._model_url, tmp_path)
            size = Path(tmp_path).stat().st_size
            if size < MIN_SPEAKER_MODEL_BYTES:
                raise RuntimeError(
                    f"Downloaded speaker model is unexpectedly small ({size} bytes)"
                )
            os.replace(tmp_path, path)
            tmp_path = None
            logger.info("Downloaded %s (%d bytes)", path, size)
            return path
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _load_extractor_sync(self) -> Any:
        if self._extractor is not None:
            return self._extractor
        model_path = self._download_model_sync()
        import sherpa_onnx  # local import keeps cold startup lean when disabled

        cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(model_path),
            num_threads=self._num_threads,
            debug=False,
            provider="cpu",
        )
        self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
        return self._extractor

    async def ensure_ready(self) -> None:
        if self._extractor is not None:
            return
        async with self._init_lock:
            if self._extractor is not None:
                return
            await asyncio.to_thread(self._load_extractor_sync)

    def _extract_sync(self, pcm16_bytes: bytes, sample_rate: int) -> np.ndarray:
        extractor = self._load_extractor_sync()
        usable = len(pcm16_bytes) - (len(pcm16_bytes) % 2)
        samples = np.frombuffer(pcm16_bytes[:usable], dtype="<i2").astype(np.float32) / 32768.0
        stream = extractor.create_stream()
        stream.accept_waveform(sample_rate, samples)
        stream.input_finished()
        if not extractor.is_ready(stream):
            raise ValueError("Audio clip was too short for speaker embedding extraction.")
        vec = np.asarray(extractor.compute(stream), dtype=np.float32)
        return _normalize_vector(vec)

    async def extract_embedding(self, pcm16_bytes: bytes, sample_rate: int = 16000) -> np.ndarray:
        await self.ensure_ready()
        return await asyncio.to_thread(self._extract_sync, pcm16_bytes, sample_rate)


@dataclass
class HouseholdMemberRecord:
    """Enrolled **Household member** storing only normalized embedding vectors."""

    member_id: str
    display_name: str
    hermes_profile: str | None = None
    embeddings: list[list[float]] = field(default_factory=list)

    def centroid(self) -> np.ndarray | None:
        if not self.embeddings:
            return None
        mat = np.asarray(self.embeddings, dtype=np.float32)
        mean = np.mean(mat, axis=0)
        return _normalize_vector(mean)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "member_id": self.member_id,
            "display_name": self.display_name,
            "hermes_profile": self.hermes_profile or "",
            "sample_count": len(self.embeddings),
            "enrolled": len(self.embeddings) > 0,
        }


@dataclass(frozen=True, slots=True)
class SpeakerRecognitionSettings:
    """Runtime settings for local household **Speaker recognition**."""

    enabled: bool = False
    threshold: float = 0.60
    min_speech_s: float = 0.8
    guest_isolation: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "threshold": round(self.threshold, 2),
            "min_speech_s": round(self.min_speech_s, 2),
            "guest_isolation": self.guest_isolation,
        }


@dataclass(frozen=True, slots=True)
class SpeakerMatchResult:
    """Outcome of comparing a speech snippet against enrolled **Household members**."""

    matched: bool
    member_id: str | None = None
    display_name: str | None = None
    confidence: float = 0.0
    hermes_profile: str | None = None
    guest_access: bool = False
    scores: dict[str, float] = field(default_factory=dict)
    latency_ms: float = 0.0
    reason: str = "disabled"

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "matched": self.matched,
            "member_id": self.member_id,
            "display_name": self.display_name,
            "confidence": round(self.confidence, 3),
            "hermes_profile": self.hermes_profile or "",
            "guest_access": self.guest_access,
            "scores": {k: round(v, 3) for k, v in self.scores.items()},
            "latency_ms": round(self.latency_ms, 1),
            "reason": self.reason,
        }

    def to_voice_context_note(self) -> str | None:
        if self.reason == "disabled":
            return None
        if self.matched and self.display_name:
            return (
                f"Speaker recognition estimate: {self.display_name} "
                f"(similarity {self.confidence:.2f}; convenience estimate only — "
                "NOT authentication and never grants Approval)."
            )
        if self.guest_access:
            return (
                "Guest access active: speaker is unknown or uncertain. "
                "Answer conversationally without Delegating to Hermes or using household memory or tools."
            )
        if self.scores:
            return (
                f"Speaker recognition estimate: unknown speaker "
                f"(best similarity {self.confidence:.2f})."
            )
        return None


class HouseholdSpeakerMatcher:
    """Manages **Household member** voice enrollment and local cosine-similarity matching."""

    def __init__(
        self,
        *,
        storage_path: str | Path | None = None,
        backend: SpeakerEmbeddingBackend | None = None,
    ) -> None:
        self._storage_path = Path(storage_path) if storage_path is not None else None
        models_dir = (
            self._storage_path.parent / "models" if self._storage_path is not None else None
        )
        self._backend: SpeakerEmbeddingBackend = backend or SherpaOnnxEmbeddingBackend(
            models_dir=models_dir
        )
        self._settings = SpeakerRecognitionSettings()
        self._members: dict[str, HouseholdMemberRecord] = {}
        self._load_from_disk()

    @property
    def settings(self) -> SpeakerRecognitionSettings:
        return self._settings

    @property
    def is_active(self) -> bool:
        """True iff recognition is enabled AND at least one member has enrolled embeddings."""
        return self._settings.enabled and any(m.embeddings for m in self._members.values())

    def get_public_snapshot(self) -> dict[str, Any]:
        members = sorted(
            self._members.values(),
            key=lambda m: (m.display_name.lower(), m.member_id),
        )
        return {
            "settings": self._settings.to_public_dict(),
            "model_name": self._backend.model_name,
            "model_ready": self._backend.is_ready,
            "members": [m.to_public_dict() for m in members],
        }

    def _load_from_disk(self) -> None:
        if self._storage_path is None or not self._storage_path.is_file():
            return
        try:
            raw = json.loads(self._storage_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to read speakers store %s: %s", self._storage_path, exc)
            return
        if not isinstance(raw, dict):
            return
        raw_settings = raw.get("settings")
        if isinstance(raw_settings, dict):
            try:
                self._settings = SpeakerRecognitionSettings(
                    enabled=bool(raw_settings.get("enabled", False)),
                    threshold=max(0.30, min(0.95, float(raw_settings.get("threshold", 0.60)))),
                    min_speech_s=max(0.4, min(5.0, float(raw_settings.get("min_speech_s", 0.8)))),
                    guest_isolation=bool(raw_settings.get("guest_isolation", False)),
                )
            except (TypeError, ValueError):
                pass
        raw_members = raw.get("members")
        if isinstance(raw_members, dict):
            for mid, item in raw_members.items():
                if (
                    not isinstance(mid, str)
                    or not _SAFE_MEMBER_ID_RE.fullmatch(mid)
                    or not isinstance(item, dict)
                ):
                    continue
                name = str(item.get("display_name") or mid).strip() or mid
                prof = item.get("hermes_profile")
                cleaned_prof = prof.strip() if isinstance(prof, str) and prof.strip() else None
                raw_embs = item.get("embeddings")
                embs: list[list[float]] = []
                if isinstance(raw_embs, list):
                    for vec in raw_embs[:MAX_SAMPLES_PER_MEMBER]:
                        if isinstance(vec, list) and vec and all(
                            isinstance(x, (int, float)) and math.isfinite(float(x)) for x in vec
                        ):
                            embs.append([float(x) for x in vec])
                self._members[mid] = HouseholdMemberRecord(
                    member_id=mid,
                    display_name=name,
                    hermes_profile=cleaned_prof,
                    embeddings=embs,
                )

    def _persist(self) -> bool:
        if self._storage_path is None:
            return False
        payload = {
            "version": SPEAKERS_SCHEMA_VERSION,
            "settings": self._settings.to_public_dict(),
            "members": {
                mid: {
                    "display_name": rec.display_name,
                    "hermes_profile": rec.hermes_profile,
                    "embeddings": rec.embeddings,
                }
                for mid, rec in sorted(self._members.items())
            },
        }
        serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        tmp_path: str | None = None
        try:
            self._storage_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(
                prefix=f".{self._storage_path.name}.",
                suffix=".tmp",
                dir=str(self._storage_path.parent),
            )
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(serialized)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self._storage_path)
            tmp_path = None
            return True
        except Exception as exc:
            logger.warning("Failed to persist speakers store %s: %s", self._storage_path, exc)
            return False
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def update_settings(
        self,
        *,
        enabled: bool | None = None,
        threshold: float | None = None,
        min_speech_s: float | None = None,
        guest_isolation: bool | None = None,
    ) -> SpeakerRecognitionSettings:
        new_enabled = self._settings.enabled if enabled is None else bool(enabled)
        new_threshold = self._settings.threshold
        if threshold is not None:
            val = float(threshold)
            if not math.isfinite(val) or not (0.30 <= val <= 0.95):
                raise ValueError("threshold must be between 0.30 and 0.95.")
            new_threshold = round(val, 2)
        new_min_speech = self._settings.min_speech_s
        if min_speech_s is not None:
            val = float(min_speech_s)
            if not math.isfinite(val) or not (0.4 <= val <= 5.0):
                raise ValueError("min_speech_s must be between 0.4 and 5.0 seconds.")
            new_min_speech = round(val, 2)
        new_guest = (
            self._settings.guest_isolation if guest_isolation is None else bool(guest_isolation)
        )
        self._settings = SpeakerRecognitionSettings(
            enabled=new_enabled,
            threshold=new_threshold,
            min_speech_s=new_min_speech,
            guest_isolation=new_guest,
        )
        self._persist()
        return self._settings

    def upsert_member(
        self,
        *,
        display_name: str,
        member_id: str | None = None,
        hermes_profile: str | None = None,
    ) -> HouseholdMemberRecord:
        cleaned_name = display_name.strip()
        if not cleaned_name:
            raise ValueError("display_name must be non-empty.")
        resolved_id = (
            member_id.strip().lower()
            if isinstance(member_id, str) and member_id.strip()
            else slugify_member_id(cleaned_name)
        )
        if not _SAFE_MEMBER_ID_RE.fullmatch(resolved_id):
            raise ValueError(
                "member_id must be 1-48 lowercase alphanumeric/hyphen/underscore characters."
            )
        cleaned_prof = (
            hermes_profile.strip()
            if isinstance(hermes_profile, str) and hermes_profile.strip()
            else None
        )
        existing = self._members.get(resolved_id)
        if existing is None:
            rec = HouseholdMemberRecord(
                member_id=resolved_id,
                display_name=cleaned_name,
                hermes_profile=cleaned_prof,
            )
            self._members[resolved_id] = rec
        else:
            existing.display_name = cleaned_name
            if hermes_profile is not None:
                existing.hermes_profile = cleaned_prof
            rec = existing
        self._persist()
        return rec

    def delete_member(self, member_id: str) -> bool:
        cleaned = member_id.strip().lower()
        if cleaned not in self._members:
            return False
        self._members.pop(cleaned, None)
        self._persist()
        return True

    def clear_member_samples(self, member_id: str) -> HouseholdMemberRecord:
        cleaned = member_id.strip().lower()
        rec = self._members.get(cleaned)
        if rec is None:
            raise KeyError(f"Unknown household member: {member_id}")
        rec.embeddings.clear()
        self._persist()
        return rec

    async def enroll_sample(
        self,
        member_id: str,
        pcm16_bytes: bytes,
        *,
        sample_rate: int = 16000,
    ) -> tuple[HouseholdMemberRecord, float]:
        """Extract and store a voice embedding for ``member_id``; discards raw PCM immediately."""
        cleaned = member_id.strip().lower()
        rec = self._members.get(cleaned)
        if rec is None:
            raise KeyError(f"Unknown household member: {member_id}")
        if sample_rate <= 0:
            raise ValueError("sample_rate must be positive.")

        duration_s = (len(pcm16_bytes) // 2) / float(sample_rate)
        if duration_s < MIN_ENROLL_DURATION_S:
            raise ValueError(
                f"Voice sample is too short ({duration_s:.2f}s); speak for at least 1-3 seconds."
            )
        if duration_s > MAX_ENROLL_DURATION_S:
            raise ValueError(
                f"Voice sample exceeds {MAX_ENROLL_DURATION_S:.0f}s maximum enrollment clip."
            )
        rms = _pcm16_rms(pcm16_bytes)
        if rms < MIN_SPEECH_RMS:
            raise ValueError(
                "Voice sample looks silent — please speak clearly and try again."
            )

        t0 = time.monotonic()
        vec = await self._backend.extract_embedding(pcm16_bytes, sample_rate=sample_rate)
        latency_ms = (time.monotonic() - t0) * 1000.0

        # Ensure embedding dimension matches any previously stored embeddings.
        if rec.embeddings and len(rec.embeddings[0]) != int(vec.shape[0]):
            rec.embeddings.clear()
        if len(rec.embeddings) >= MAX_SAMPLES_PER_MEMBER:
            rec.embeddings.pop(0)
        rec.embeddings.append([round(float(x), 6) for x in vec.tolist()])
        self._persist()
        return rec, latency_ms

    async def identify(
        self,
        pcm16_bytes: bytes,
        *,
        sample_rate: int = 16000,
        force: bool = False,
    ) -> SpeakerMatchResult:
        """Compare ``pcm16_bytes`` against enrolled **Household members**."""
        if not force and not self._settings.enabled:
            return SpeakerMatchResult(matched=False, reason="disabled")

        enrolled = [m for m in self._members.values() if m.embeddings]
        if not enrolled:
            return SpeakerMatchResult(
                matched=False,
                guest_access=bool(self._settings.guest_isolation and self._settings.enabled),
                reason="no_enrolled_members",
            )

        duration_s = (len(pcm16_bytes) // 2) / float(sample_rate)
        if duration_s < self._settings.min_speech_s:
            return SpeakerMatchResult(
                matched=False,
                guest_access=bool(self._settings.guest_isolation and self._settings.enabled),
                reason="too_short",
            )
        if _pcm16_rms(pcm16_bytes) < MIN_SPEECH_RMS:
            return SpeakerMatchResult(
                matched=False,
                guest_access=bool(self._settings.guest_isolation and self._settings.enabled),
                reason="silent",
            )

        t0 = time.monotonic()
        probe = await self._backend.extract_embedding(pcm16_bytes, sample_rate=sample_rate)
        latency_ms = (time.monotonic() - t0) * 1000.0

        scores: dict[str, float] = {}
        best_member: HouseholdMemberRecord | None = None
        best_score = -1.0

        for member in enrolled:
            centroid = member.centroid()
            if centroid is None or centroid.shape != probe.shape:
                continue
            sim = float(np.dot(probe, centroid))
            # Clamp to [-1, 1] for clean display.
            sim = max(-1.0, min(1.0, sim))
            scores[member.member_id] = sim
            if sim > best_score:
                best_score = sim
                best_member = member

        if best_member is not None and best_score >= self._settings.threshold:
            return SpeakerMatchResult(
                matched=True,
                member_id=best_member.member_id,
                display_name=best_member.display_name,
                confidence=best_score,
                hermes_profile=best_member.hermes_profile,
                guest_access=False,
                scores=scores,
                latency_ms=latency_ms,
                reason="matched",
            )

        return SpeakerMatchResult(
            matched=False,
            member_id=None,
            display_name=None,
            confidence=max(0.0, best_score),
            hermes_profile=None,
            guest_access=bool(self._settings.guest_isolation and self._settings.enabled),
            scores=scores,
            latency_ms=latency_ms,
            reason="below_threshold",
        )
